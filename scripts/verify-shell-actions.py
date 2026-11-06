#!/usr/bin/env python3
"""Native Shell action consumption using real input receipts and native editors.

A C client owns its Wayland connection and both authenticated control peers.
The Python observer only reads snapshots/metrics; all positive activation goes
through shell_action on that client's actual registered peer. XTest drives only
this verifier's private Xvfb/winit session. No Qt, remote lease, popup or launch
claim is made, and legacy mutation entrypoints remain outside this slice.
"""
import argparse
import ctypes
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time
import traceback

from control_client import ControlClient
from display_lease import DisplayLease, wait_xserver

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('popup_native_helpers', ROOT / 'scripts/verify-popup-focus.py')
_helpers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_helpers)
digest, wait, read_json, reference_processes, stop = (
    _helpers.digest, _helpers.wait, _helpers.read_json, _helpers.reference_processes, _helpers.stop)


def build_client(build):
    build.mkdir(parents=True, exist_ok=False, mode=0o700)
    scanner = ROOT / '.local/sysroot/usr/bin/wayland-scanner'
    protocols = {
        'xdg-shell': ROOT / '.local/qt-sdk/share/qt6/wayland/protocols/xdg-shell/xdg-shell.xml',
        'luma-shell-input': ROOT / 'protocols/luma-shell-input-v1.xml',
    }
    for name, source in protocols.items():
        for mode, suffix in [('client-header', '-client.h'), ('private-code', '.c')]:
            subprocess.run([str(scanner), mode, str(source), str(build / (name + suffix))], check=True)
    binary = build / 'shell-action-probe'
    command = ['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
               '-I' + str(ROOT / '.local/sysroot/usr/include'), '-I' + str(build),
               str(ROOT / 'tests/clients/shell_action_probe.c'),
               *[str(build / (name + '.c')) for name in protocols],
               '-l:libwayland-client.so.0', '-o', str(binary)]
    completed = subprocess.run(command, capture_output=True, text=True)
    (build / 'build.log').write_text(completed.stdout + completed.stderr)
    completed.check_returncode()
    info = {'binary': str(binary), 'sha256': digest(binary), 'command': command,
            'protocol_sha256': {str(p): digest(p) for p in protocols.values()},
            'scanner_sha256': digest(scanner), 'source_sha256': digest(ROOT / 'tests/clients/shell_action_probe.c')}
    (build / 'build.json').write_text(json.dumps(info, indent=2) + '\n')
    return binary, info


class Input(_helpers.Input):
    def high_button(self, x, y, button=21):
        class XErrorEvent(ctypes.Structure):
            _fields_ = [('type', ctypes.c_int), ('display', ctypes.c_void_p),
                        ('resourceid', ctypes.c_ulong), ('serial', ctypes.c_ulong),
                        ('error_code', ctypes.c_ubyte), ('request_code', ctypes.c_ubyte),
                        ('minor_code', ctypes.c_ubyte)]

        self.xlib.XGetPointerMapping.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int]
        self.xlib.XGetPointerMapping.restype = ctypes.c_int
        mapping = (ctypes.c_ubyte * 256)()
        count = self.xlib.XGetPointerMapping(self.display, mapping, len(mapping))
        result = {'kind': 'high_button_pair', 'button': button, 'x': x, 'y': y,
                  'pointer_mapping_count': count, 'pointer_mapping': list(mapping)[:count], 'x_errors': []}
        callback_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(XErrorEvent))

        @callback_type
        def error_handler(_display, event):
            event = event.contents
            result['x_errors'].append({name: getattr(event, name) for name in
                                       ['resourceid', 'serial', 'error_code', 'request_code', 'minor_code']})
            return 0

        # Unsupported XTest button requests can produce BadValue asynchronously.
        # Catch only this private display's probe requests so the verifier still
        # reaches finally and preserves its evidence and owned-process cleanup.
        self.xlib.XSync(self.display, 0)
        self.xlib.XSetErrorHandler.argtypes = [ctypes.c_void_p]
        self.xlib.XSetErrorHandler.restype = ctypes.c_void_p
        previous = self.xlib.XSetErrorHandler(ctypes.cast(error_handler, ctypes.c_void_p))
        try:
            result['injected_ns'] = time.monotonic_ns()
            result['motion_queued'] = bool(self.xtst.XTestFakeMotionEvent(self.display, -1, x, y, 0))
            result['button_queued'] = [bool(self.xtst.XTestFakeButtonEvent(self.display, button, pressed, 0))
                                       for pressed in [1, 0]]
            self.xlib.XSync(self.display, 0)
            result['xsync_ns'] = time.monotonic_ns()
        finally:
            self.xlib.XSetErrorHandler(previous)
        return result

    def motion(self, x, y):
        started = time.monotonic_ns()
        if not self.xtst.XTestFakeMotionEvent(self.display, -1, x, y, 0):
            raise RuntimeError('XTest pointer motion failed')
        self.xlib.XSync(self.display, 0)
        return {'kind': 'motion', 'x': x, 'y': y, 'injected_ns': started,
                'xsync_ns': time.monotonic_ns()}

    def key_state(self, name, pressed):
        code = self.xlib.XKeysymToKeycode(self.display, self.xlib.XStringToKeysym(name.encode()))
        if not code:
            raise ValueError(name)
        started = time.monotonic_ns()
        if not self.xtst.XTestFakeKeyEvent(self.display, code, int(pressed), 0):
            raise RuntimeError('XTest key injection failed')
        self.xlib.XSync(self.display, 0)
        return {'keysym': name, 'x11_keycode': code, 'evdev_keycode': code - 8,
                'pressed': pressed, 'injected_ns': started, 'xsync_ns': time.monotonic_ns()}

    def root_window(self):
        self.xlib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        self.xlib.XDefaultRootWindow.restype = ctypes.c_ulong
        return self.xlib.XDefaultRootWindow(self.display)


class Fixture:
    def __init__(self, binary, mode, env, run):
        self.mode, self.seq = mode, 0
        self.path = run / (mode + '.json')
        self.events_path = run / (mode + '-events.jsonl')
        environment = dict(env, LUMA_SHELL_ACTION_LOG=str(self.path),
                           LUMA_SHELL_ACTION_EVENTS=str(self.events_path), WAYLAND_DEBUG='client')
        with (run / (mode + '.log')).open('xb') as log:
            self.process = subprocess.Popen([str(binary), mode], env=environment,
                                            stdin=subprocess.PIPE, stdout=log, stderr=log,
                                            start_new_session=True)

    def state(self):
        if self.process.poll() is not None:
            raise RuntimeError(f'{self.mode} exited {self.process.returncode}: {read_json(self.path)}')
        return read_json(self.path)

    def events(self, after=0):
        text = self.events_path.read_text()
        lines = text.split('\n')[:-1]
        return [value for line in lines if line and (value := json.loads(line))['n'] > after]

    def send(self, command):
        self.seq += 1
        self.process.stdin.write((command + '\n').encode())
        self.process.stdin.flush()

    def command(self, command):
        self.send(command)
        return wait(lambda: (state if (state := self.state()).get('sync_seq') == self.seq else None),
                    self.mode + ' command sync: ' + command)

    def close(self):
        if self.process.poll() is None:
            try:
                self.process.stdin.write(b'quit\n')
                self.process.stdin.flush()
                self.process.wait(timeout=3)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                stop(self.process)
        self.process.stdin.close()


def matched_pair(events, kind, code, receipt_expected):
    actual = [e for e in events if e['event'] == kind]
    assert len(actual) == 2 and [e['state'] for e in actual] == [1, 0], actual
    assert all(e['code'] == code for e in actual), actual
    for event in actual:
        receipt = event['receipt']
        assert bool(receipt) == receipt_expected and event['matched'] == receipt_expected, actual
        if receipt:
            metadata = [e for e in events if e['event'] == 'receipt_' + kind and e['receipt'] == receipt]
            assert len(metadata) == 1, metadata
            metadata = metadata[0]
            assert metadata['n'] < event['n'], (metadata, event)
            assert all(metadata[k] == event[k] for k in ['surface', 'device', 'feed', 'serial', 'code', 'state']), (metadata, event)
    if receipt_expected:
        assert len({e['receipt'] for e in actual}) == 2
    else:
        assert not [e for e in events if e['event'] == 'receipt_' + kind]
    return actual


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--core', type=Path, default=ROOT / 'target/debug/luma-compositor')
    parser.add_argument('--expected-core-sha256')
    parser.add_argument('--core-source-manifest', type=Path,
                        help='Declared build-source freeze; separate from current workspace observations')
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--build-only', action='store_true')
    parser.add_argument('--high-button-only', action='store_true',
                        help='Separate button-21/0x120 focus-barrier probe; unsupported host input is not a pass')
    parser.add_argument('--minimize-barrier-only', choices=['control', 'native'],
                        help='Delay a real unspent gesture across a later explicit minimize request')
    args = parser.parse_args()
    run = (args.output_dir or ROOT / '.local/verification' /
           f"shell-actions-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}").resolve()
    binary, build_info = build_client(ROOT / '.local' / ('build-' + run.name))
    if args.build_only:
        print(json.dumps(build_info, indent=2))
        return 0
    core_binary = args.core.resolve()
    if args.expected_core_sha256 and digest(core_binary) != args.expected_core_sha256:
        raise RuntimeError('Core artifact differs from the requested freeze')
    build_source = None
    if args.core_source_manifest:
        manifest = args.core_source_manifest.resolve()
        build_source = {'path': str(manifest), 'sha256': digest(manifest), **read_json(manifest)}
        assert build_source['core_sha256'] == digest(core_binary), 'Build-source freeze has another ELF'
    run.mkdir(parents=True, exist_ok=False, mode=0o700)
    sources = [Path(__file__).resolve(), ROOT / 'tests/clients/shell_action_probe.c',
               ROOT / 'scripts/verify-popup-focus.py', ROOT / 'scripts/control_client.py',
               ROOT / 'scripts/display_lease.py', ROOT / 'scripts/env.sh',
               ROOT / 'Cargo.toml', ROOT / 'Cargo.lock', ROOT / 'crates/luma-compositor/Cargo.toml',
               ROOT / 'dependencies/smithay/source.json']
    sources += sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs'))
    sources += sorted((ROOT / 'dependencies/smithay').glob('*.patch'))
    sources += sorted((ROOT / 'protocols').glob('*.xml'))
    source_hashes = lambda: {str(p.relative_to(ROOT)): digest(p) for p in sources}
    result = {'scope': __doc__, 'command': list(os.sys.argv), 'checks': [], 'source_sha256': source_hashes(),
              'fixture_build': build_info, 'declared_compositor_build_source': build_source,
              'reference_process_start': reference_processes(),
              'passed': False, 'gpu_validation': False, 'qt_validation': False,
              'remote_validation': False, 'action_consumption_validation': True,
              'global_mutation_enforcement': False,
              'mode': ('minimize-barrier-' + args.minimize_barrier_only if args.minimize_barrier_only
                       else 'high-button-only' if args.high_button_only else 'native-complete-pair'),
              'limitations': ['Raw native probe has no Qt, Fcitx, XWayland, AT-SPI or actual Shell UI.',
                              'Only the new native complete-pointer-pair activate_window action is exercised.',
                              'Legacy control mutations and applications.sock are not closed or accepted as positive substitutes.',
                              'No remote lease, popup-destroy, deferred X11 activation, launch, TTL or capacity runtime claim.']}
    if args.minimize_barrier_only:
        result['scope'] = ('Native real unspent Shell gestures across later accepted ' +
                           args.minimize_barrier_only + ' minimize requests; no global authority closure')
    shutil.copy2(__file__, run / 'verification-script.py')
    shutil.copy2(ROOT / 'tests/clients/shell_action_probe.c', run / 'shell_action_probe.c')
    shutil.copy2(ROOT / 'protocols/luma-shell-input-v1.xml', run / 'luma-shell-input-v1.xml')
    if build_source:
        shutil.copy2(args.core_source_manifest, run / 'declared-core-source.json')
        result['workspace_differs_from_declared_build'] = [
            name for name, expected in build_source['source_sha256'].items()
            if name in result['source_sha256'] and result['source_sha256'][name] != expected]
    runtime = Path(tempfile.mkdtemp(prefix=f'luma-{os.getuid()}-action-'))
    children, clients, owned_paths = [], [], {}
    lease = injection = control = None
    held_keys = set()
    env = os.environ.copy()
    for key in list(env):
        if key.startswith('LUMA_') or key in ['WAYLAND_DISPLAY', 'SESSION_MANAGER', 'DBUS_SESSION_BUS_ADDRESS']:
            env.pop(key, None)
    env.update(XDG_RUNTIME_DIR=str(runtime), XDG_CONFIG_HOME=str(run / 'config'),
               XDG_DATA_HOME=str(run / 'data'), XDG_CACHE_HOME=str(run / 'cache'),
               LIBGL_ALWAYS_SOFTWARE='1', WINIT_UNIX_BACKEND='x11', RUST_LOG='info',
               LD_LIBRARY_PATH=str(ROOT / '.local/sysroot/usr/lib/x86_64-linux-gnu') + ':' + env.get('LD_LIBRARY_PATH', ''))

    def launch(argv, name, pass_fds=()):
        with (run / (name + '.log')).open('xb') as log:
            process = subprocess.Popen(argv, env=env, stdout=log, stderr=log, cwd=ROOT,
                                       start_new_session=True, pass_fds=pass_fds)
        children.append(process)
        return process

    def record(name, condition=True, **details):
        result['checks'].append({'name': name, 'passed': bool(condition), **details})
        print(name + ': ' + str(bool(condition)), flush=True)
        if not condition:
            raise AssertionError(name)

    try:
        token = secrets.token_urlsafe(32)
        (runtime / 'control.token').write_text(token)
        (runtime / 'control.token').chmod(0o600)
        env['LUMA_CONTROL_TOKEN'] = token
        lease = DisplayLease(100, 200)
        env.update(DISPLAY=f':{lease.number}', XAUTHORITY=str(run / 'Xauthority'))
        subprocess.run(['xauth', '-f', env['XAUTHORITY'], 'add', env['DISPLAY'], '.', secrets.token_hex(16)],
                       check=True, capture_output=True)
        xvfb = launch(['Xvfb', env['DISPLAY'], '-screen', '0', '1280x800x24', '-nolisten', 'tcp',
                      '-auth', env['XAUTHORITY'], '-noreset'], 'xvfb', (lease.fd,))
        wait_xserver(xvfb, lease.number)
        for path in [Path(f'/tmp/.X11-unix/X{lease.number}'), Path(f'/tmp/.X{lease.number}-lock')]:
            stat = path.stat(); owned_paths[path] = (stat.st_dev, stat.st_ino, stat.st_uid)
        core = launch([str(core_binary)], 'compositor')

        def ready():
            if core.poll() is not None:
                raise RuntimeError(f'core exited {core.returncode}')
            return next((line.split()[1] for line in (run / 'compositor.log').read_text().splitlines()
                         if line.startswith('LUMA_READY ')), None)

        env['WAYLAND_DISPLAY'] = wait(ready, 'core startup', 20)
        actual_core = digest(f'/proc/{core.pid}/exe')
        assert actual_core == digest(core_binary)
        result['compositor_build'] = {'sha256': actual_core, 'pid': core.pid, 'binary': str(core_binary),
                                      'running_exe_verified': True}
        result['session'] = {'runtime': str(runtime), 'display': env['DISPLAY'],
                             'wayland_display': env['WAYLAND_DISPLAY'], 'xvfb_pid': xvfb.pid}
        host = subprocess.check_output(['xdotool', 'search', '--pid', str(core.pid), '--name', '^Luma Desktop$'],
                                       env=env, text=True).strip()
        assert host.isdecimal()
        injection = Input(env['DISPLAY'], env['XAUTHORITY'])
        injection.focus(int(host))
        control = ControlClient(runtime)
        for name in ['app-a', 'app-b', 'shell']:
            client = Fixture(binary, name, env, run); clients.append(client)
            wait(lambda: client.state().get('configured'), name + ' configured')
        app_a, app_b, shell = clients
        result['fixture_pids'] = {c.mode: c.process.pid for c in clients}
        result['running_fixture_sha256'] = {c.mode: digest(f'/proc/{c.process.pid}/exe') for c in clients}

        def window(client):
            return next((w for w in control.state()['state']['windows']
                         if w['title'] == 'Luma Shell Action ' + client.mode and w['buffer']), None)

        identities = {c.mode: wait(lambda: window(c), c.mode + ' mapped')['id'] for c in clients}
        result['window_ids'] = identities

        def metrics():
            return control.request('metrics')

        def states():
            return {c.mode: c.state() for c in clients}

        def sync_all():
            return {c.mode: c.command('sync') for c in clients}

        def click_point(client):
            model = control.state()['state']
            target = window(client)
            # Choose an actual pixel outside every other mapped window. This
            # avoids depending on stacking order or guessed layout coordinates.
            for y in range(target['y'] + 8, target['y'] + target['height'] - 8, 8):
                for x in range(target['x'] + 8, target['x'] + target['width'] - 8, 8):
                    occupied = any(w['id'] != target['id'] and w.get('mapped', True) and
                                   not w.get('minimized') and w['x'] <= x < w['x'] + w['width'] and
                                   w['y'] <= y < w['y'] + w['height'] for w in model['windows'])
                    if not occupied:
                        return x, y
            raise AssertionError('No unoccluded test pixel for ' + client.mode)

        def click(client):
            x, y = click_point(client)
            event = {'kind': 'button_pair', 'client': client.mode, 'x': x, 'y': y,
                     'injected_ns': time.monotonic_ns()}
            injection.click(x, y)
            event['xsync_ns'] = time.monotonic_ns()
            result.setdefault('input_sequence', []).append(event)
            return event

        def text_at(client, character):
            before = sync_all()
            assert before[client.mode]['keyboard_focus'] == before[client.mode]['surface'], before
            event = injection.key(character)
            result.setdefault('input_sequence', []).append(event)
            wait(lambda: client.state()['key_releases'] == before[client.mode]['key_releases'] + 1,
                 client.mode + ' receives ordinary key after action reply')
            after = sync_all()
            assert after[client.mode]['text'] == before[client.mode]['text'] + character, (before, after)
            for other in clients:
                if other is not client:
                    assert after[other.mode]['text'] == before[other.mode]['text'], (before, after)
                    assert after[other.mode]['keys'] == before[other.mode]['keys'], (before, after)
            actual = [e for e in client.events(before[client.mode]['event_count']) if e['event'] == 'key']
            assert len(actual) == 2 and [e['state'] for e in actual] == [1, 0], actual
            assert all(e['receipt'] is None for e in actual), actual
            return {'input': event, 'actual_key_events': actual, 'before': before, 'after': after}

        def choose_physical(client):
            event = click(client)
            wait(lambda: client.state()['keyboard_focus'] == client.state()['surface'],
                 client.mode + ' actual keyboard enter after physical click')
            client.command('sync')
            return event

        def pointer_pairs():
            before = shell.state()
            event = click(shell)
            devices = [before['pointer']]
            if before['extra_pointer']:
                devices.append(before['extra_pointer'])
            wait(lambda: shell.state()['button_releases'] == before['button_releases'] + len(devices),
                 'actual Shell pointer release on each real device')
            shell.command('sync')
            events = shell.events(before['event_count'])
            pairs = {}
            for device in devices:
                device_events = [e for e in events if e['device'] == device]
                pairs[device] = matched_pair(device_events, 'button', 272, True)
            assert shell.state()['mismatched'] == 0
            if len(devices) == 2:
                a, b = (pairs[d] for d in devices)
                assert [e['serial'] for e in a] == [e['serial'] for e in b], pairs
                assert [e['event_time'] for e in a] == [e['event_time'] for e in b], pairs
                assert {e['receipt'] for e in a}.isdisjoint(e['receipt'] for e in b), pairs
            proof = {'input': event, 'events': events, 'pairs': pairs}
            result.setdefault('gesture_captures', []).append(proof)
            return pairs, proof

        def action(pair, target, *, generation=None, action_id=None):
            state = shell.state()
            return {'command': 'shell_action', 'id': 1000 + shell.seq,
                    'epoch': state['epoch'], 'action_id': action_id or secrets.token_hex(16),
                    'shell_generation': generation or state['shell_generation'], 'actor': 'input',
                    'trigger': {'press': pair[0]['receipt'], 'release': pair[1]['receipt']},
                    'action': {'type': 'activate_window', 'window': str(identities[target.mode])}}

        def submit(payload, peer=0):
            wire = json.dumps(payload, separators=(',', ':'))
            state = shell.command(f'rpc {peer} {wire}')
            reply = state['reply']
            assert state['reply_seq'] == shell.seq and state['reply_peer'] == peer
            assert reply['id'] == payload['id'] and reply['event'] == 'reply', reply
            entry = {'peer': peer, 'request': payload, 'reply': reply, 'received_ns': time.monotonic_ns()}
            result.setdefault('actions', []).append(entry)
            return entry

        def accepted(entry, target, character, replay=False):
            reply = entry['reply']
            assert reply['status'] == 'accepted' and reply['consumed'] is True, entry
            assert reply['replayed'] is replay and reply['action_state'] == 'applied', entry
            assert reply['action_id'] == entry['request']['action_id'], entry
            wait(lambda: target.state()['keyboard_focus'] == target.state()['surface'],
                 target.mode + ' actual focus after new action')
            return text_at(target, character)

        def rejected(entry, unchanged, character, reason):
            reply = entry['reply']
            assert reply['status'] == 'rejected' and reply['consumed'] is False and reply.get('reason') == reason, entry
            assert reply['action_id'] == entry['request']['action_id'] and reply['replayed'] is False, entry
            # The synchronous response and subsequent Wayland sync form a real
            # server-processing barrier. A new key must still reach this editor.
            return text_at(unchanged, character)

        # Registration and actual editor calibration use physical clicks only;
        # the observer never calls activate, activate_application or switcher.
        registered = shell.command('register')
        assert registered['reply']['status'] == 'accepted', registered
        registration = metrics()['shell_registration']
        wait(lambda: window(shell)['role'] == 'shell', 'actual Shell role and dock layout')
        record('same process owns real Wayland client and unique authenticated Shell peer',
               registration['pid'] == shell.process.pid and
               str(registration['generation']) == registered['shell_generation'] and
               registered['epoch'] == control.epoch and all(window(c)['role'] == 'application' for c in [app_a, app_b]),
               registration=registration, state=registered, window_ids=identities)
        choose_physical(app_a)
        calibration_a = text_at(app_a, 'a')
        choose_physical(app_b)
        calibration_b = text_at(app_b, 'b')
        record('independent native editors receive only their own actual input',
               app_a.state()['receipts'] == app_b.state()['receipts'] == 0,
               app_a=calibration_a, app_b=calibration_b)

        if args.minimize_barrier_only:
            def minimize(client):
                if args.minimize_barrier_only == 'control':
                    reply = control.request('minimize', window=identities[client.mode])
                    assert reply['status'] == 'accepted', reply
                    request = {'protocol': 'control', 'reply': reply}
                else:
                    before = client.state()
                    after = client.command('minimize')
                    request = {'protocol': 'xdg_toplevel.set_minimized',
                               'before': before, 'after_roundtrip': after}
                wait(lambda: window(client)['minimized'] and not window(client)['active'],
                     client.mode + ' explicitly minimized')
                return {**request, 'state': control.state(), 'clients': sync_all(), 'metrics': metrics()}

            # Invalid requests must not supersede a valid physical intention.
            # This negative case also proves the baseline pair can be consumed.
            pairs, capture = pointer_pairs()
            pair = pairs[shell.state()['pointer']]
            denied = control.request('minimize', window=identities[shell.mode])
            assert denied['status'] == 'rejected' and denied['reason'] == 'unsupported_window_role_or_backend', denied
            valid = submit(action(pair, app_a))
            proof = accepted(valid, app_a, 'c')
            record('rejected Shell minimize leaves the original valid gesture usable',
                   capture=capture, denied=denied, action=valid, editor=proof)

            # No additional host key/click intervenes between the original pair
            # and minimizing. Thus the minimize itself must cancel the old
            # intention, including when a background/already hidden app asks.
            for state in ['active', 'inactive', 'already-minimized']:
                if state == 'active':
                    choose_physical(app_a)
                else:
                    choose_physical(app_b)
                if state == 'already-minimized':
                    minimize(app_a)
                pairs, capture = pointer_pairs()
                payload = action(pairs[shell.state()['pointer']], app_a)
                minimized = minimize(app_a)
                assert window(app_b)['active'] and not window(app_a)['visible']
                entry = submit(payload)
                # Save the exact old/new ordering even on a failing baseline.
                evidence = {'target_state': state, 'capture': capture,
                            'minimized': minimized, 'action': entry}
                result.setdefault('minimize_attempts', []).append(evidence)
                proof = rejected(entry, app_b, 'd', 'stale_focus_choice')
                assert window(app_a)['minimized'] and not window(app_a)['visible']
                record('accepted ' + state + ' minimize rejects the unspent older gesture',
                       **evidence, editor=proof)
                pairs, capture = pointer_pairs()
                entry = submit(action(pairs[shell.state()['pointer']], app_a))
                proof = accepted(entry, app_a, 'e')
                assert not window(app_a)['minimized'] and window(app_a)['visible']
                record('fresh gesture restores after ' + state + ' minimize',
                       capture=capture, action=entry, editor=proof)
            final = metrics()
            record('minimize barrier leaves actual key/button state drained',
                   final['keyboard_pressed_count'] == final['keyboard_forwarded_pressed_count'] == 0 and
                   final['pointer_buttons_pressed'] == final['pointer_internal_pressed_count'] == 0,
                   metrics=final, clients=sync_all())
        elif args.high_button_only:
            pairs, capture = pointer_pairs()
            original_pair = pairs[shell.state()['pointer']]
            original_payload = action(original_pair, app_b)
            assert not result.get('actions'), 'The original pair must never have been submitted'
            before = app_a.state()
            x, y = click_point(app_a)
            high = injection.high_button(x, y)
            result['high_button_injection'] = high
            result['input_sequence'].append(high)
            result['original_unspent_capture'] = capture
            if high['x_errors'] or not high['motion_queued'] or not all(high['button_queued']):
                result['uncovered'] = 'Private Xvfb rejected button 21; no unsupported-code host focus choice was proved'
                raise AssertionError(result['uncovered'])
            wait(lambda: app_a.state()['button_releases'] == before['button_releases'] + 1,
                 'actual button 21 reaches the native application')
            app_a.command('sync')
            events = app_a.events(before['event_count'])
            actual = matched_pair(events, 'button', 0x120, False)
            assert high['injected_ns'] > original_pair[1]['time_ns']
            assert app_a.state()['keyboard_focus'] == app_a.state()['surface']
            record('actual XTest button 21 maps to a received 0x120 native focus choice',
                   injection=high, events=events, actual=actual, original_capture=capture)
            delayed = submit(original_payload)
            editor = rejected(delayed, app_a, 'z', 'stale_focus_choice')
            record('unsupported pointer code revokes the unspent earlier action without authorizing a new one',
                   action=delayed, editor=editor, metrics=metrics())
        else:
            pairs, capture = pointer_pairs()
            pair = pairs[shell.state()['pointer']]
            first_payload = action(pair, app_a)
            first = submit(first_payload)
            proof = accepted(first, app_a, 'c')
            record('complete actual pointer gesture activates the requested real editor',
                   capture=capture, action=first, editor=proof)

            choose_physical(app_b)
            replay = submit(first_payload)
            proof = accepted(replay, app_b, 'd', replay=True)
            record('exact action retry returns the prior result without repeating activation', action=replay, editor=proof)

            conflict_payload = {**first_payload, 'action': {'type': 'activate_window', 'window': str(identities[app_b.mode])}}
            conflict = submit(conflict_payload)
            proof = rejected(conflict, app_b, 'e', 'action_id_conflict')
            record('reusing an action id with a changed immutable target is rejected', action=conflict, editor=proof)

            duplicate = submit(action(pair, app_a))
            proof = rejected(duplicate, app_b, 'f', 'gesture_consumed')
            record('a new action id cannot consume the same gesture twice', action=duplicate, editor=proof)

            delayed_pairs, delayed_capture = pointer_pairs()
            delayed_pair = delayed_pairs[shell.state()['pointer']]
            delayed_payload = action(delayed_pair, app_b)
            previous_receipts = {receipt for entry in result['actions']
                                 for receipt in entry['request']['trigger'].values()}
            assert all(e['receipt'] not in previous_receipts for e in delayed_pair)
            before_external = app_a.state()
            external_click = choose_physical(app_a)
            external_events = app_a.events(before_external['event_count'])
            external_pair = matched_pair(external_events, 'button', 272, False)
            assert external_click['injected_ns'] > delayed_pair[1]['time_ns']
            delayed = submit(delayed_payload)
            proof = rejected(delayed, app_a, 'q', 'stale_focus_choice')
            record('newer physical focus choice rejects an unspent earlier Shell gesture',
                   original_capture=delayed_capture, external_click=external_click,
                   external_events=external_events, external_pair=external_pair,
                   action=delayed, editor=proof)
            choose_physical(app_b)

            old_pairs, old_capture = pointer_pairs()
            new_pairs, new_capture = pointer_pairs()
            device = shell.state()['pointer']
            false_pair = [old_pairs[device][0], new_pairs[device][1]]
            assert false_pair[0]['code'] == false_pair[1]['code'] == 272
            crossed = submit(action(false_pair, app_a))
            proof = rejected(crossed, app_b, 'g', 'gesture_mismatch')
            record('same-code edges from different real clicks cannot form an action',
                   first_capture=old_capture, second_capture=new_capture, action=crossed, editor=proof)
            valid_after_cross = submit(action(new_pairs[device], app_a))
            proof = accepted(valid_after_cross, app_a, 'h')
            record('rejecting a false pair does not spend the independently valid gesture',
                   action=valid_after_cross, editor=proof)

            second = shell.command('register2')
            assert second['reply']['status'] == 'rejected' and second['reply']['reason'] == 'shell_in_use', second
            assert metrics()['shell_registration'] == registration
            pairs, capture = pointer_pairs()
            peer_payload = action(pairs[device], app_b)
            wrong_peer = submit(peer_payload, peer=1)
            proof = rejected(wrong_peer, app_a, 'i', 'shell_peer_mismatch')
            record('same PID second peer cannot register or use the actual owner receipts',
                   second_registration_reply=second['reply'], action=wrong_peer, capture=capture, editor=proof)
            real_peer = submit(peer_payload)
            proof = accepted(real_peer, app_b, 'j')
            record('the real owner can consume its gesture after a second peer rejection', action=real_peer, editor=proof)

            shell.command('extra_pointer')
            assert shell.state()['extra_pointer'] and shell.state()['extra_pointer_feed']
            # A newly bound Smithay pointer does not replay the current enter.
            # Establish both devices through an actual leave/re-enter, instead of
            # copying the first device's focus into the second one's callback state.
            before_move = shell.state()
            assert not any(w.get('visible') and w['x'] <= 0 < w['x'] + w['width'] and
                           w['y'] <= 0 < w['y'] + w['height'] for w in control.state()['state']['windows'])
            moved = injection.motion(0, 0)
            result['input_sequence'].append(moved)
            wait(lambda: shell.state()['pointer_focus'] == 0, 'actual pointer leaves Shell after second device bind')
            shell.command('sync')
            result['second_pointer_setup'] = {'motion': moved, 'before': before_move,
                                              'events': shell.events(before_move['event_count'])}
            pairs, capture = pointer_pairs()
            primary, extra = shell.state()['pointer'], shell.state()['extra_pointer']
            for device in [primary, extra]:
                enters = [e for e in capture['events'] if e['device'] == device and e['event'] == 'pointer_enter']
                assert len(enters) == 1 and enters[0]['n'] < pairs[device][0]['n'], capture
            mixed = submit(action([pairs[primary][0], pairs[extra][1]], app_a))
            proof = rejected(mixed, app_b, 'k', 'gesture_mismatch')
            record('one physical click cannot mix press and release across two feeds', action=mixed, capture=capture, editor=proof)
            one_copy = submit(action(pairs[primary], app_a))
            proof = accepted(one_copy, app_a, 'l')
            other_copy = submit(action(pairs[extra], app_b))
            no_repeat = rejected(other_copy, app_a, 'm', 'gesture_consumed')
            record('spending one feed copy revokes every copy of the same physical gesture',
                   accepted=one_copy, accepted_editor=proof, rejected=other_copy, unchanged_editor=no_repeat)

            pairs, capture = pointer_pairs()
            old_payload = action(pairs[primary], app_b)
            old_generation = shell.state()['shell_generation']
            shell.command('close2')
            shell.command('revoke')
            revoked = wait(lambda: (m if (m := metrics())['shell_registration'] is None else None), 'owner EOF processed')
            new_state = shell.command('register')
            assert new_state['reply']['status'] == 'accepted'
            new_registration = metrics()['shell_registration']
            assert int(new_state['shell_generation']) > int(old_generation)
            assert new_registration['peer_id'] != registration['peer_id']
            old_request = submit(old_payload)
            proof = rejected(old_request, app_a, 'n', 'shell_generation_mismatch')
            old_receipts_new_generation = submit(action(pairs[primary], app_b))
            no_laundering = rejected(old_receipts_new_generation, app_a, 'o', 'receipt_unavailable')
            record('owner EOF and new registration reject old identity and relabeled old receipts',
                   old_generation=old_generation, new_registration=new_registration,
                   revoked_metrics=revoked, capture=capture, old_request=old_request, unchanged_editor=proof,
                   relabeled_request=old_receipts_new_generation, relabeled_editor=no_laundering)
            pairs, capture = pointer_pairs()
            recovery = submit(action(pairs[shell.state()['pointer']], app_b))
            proof = accepted(recovery, app_b, 'p')
            record('new registration succeeds only with fresh actual input', action=recovery, capture=capture, editor=proof)

            final = metrics()
            final_states = sync_all()
            record('all real input states are drained and receipt matching stays exact',
                   all(s['mismatched'] == 0 for s in final_states.values()) and
                   final['keyboard_pressed_count'] == final['keyboard_forwarded_pressed_count'] == 0 and
                   final['pointer_buttons_pressed'] == final['pointer_internal_pressed_count'] == 0,
                   metrics=final, client_states=final_states)
        result['passed'] = True
    except BaseException:
        result['exception'] = traceback.format_exc()
        print(result['exception'], flush=True)
        result['failure_client_states'] = {c.mode: read_json(c.path) for c in clients}
        if control:
            try:
                result['failure_metrics'] = control.request('metrics')
            except Exception as error:
                result['failure_metrics_error'] = repr(error)
    finally:
        if injection:
            for key in held_keys:
                injection.key_state(key, False)
        if control:
            control.close()
        if injection:
            injection.close()
        for client in reversed(clients):
            client.close()
        for process in reversed(children):
            stop(process)
        for path, identity in owned_paths.items():
            if path.exists():
                stat = path.stat()
                if (stat.st_dev, stat.st_ino, stat.st_uid) == identity:
                    path.unlink()
                    result.setdefault('removed_owned_stale_display_paths', []).append(str(path))
        if lease:
            lease.close()
        shutil.rmtree(runtime)
        result['process_exits'] = {**{c.mode: c.process.returncode for c in clients},
                                   **{str(p.pid): p.returncode for p in children}}
        result['owned_pids'] = [p.pid for p in children] + [c.process.pid for c in clients]
        result['remaining_pids'] = [pid for pid in result['owned_pids'] if Path(f'/proc/{pid}').exists()]
        result['remaining_owned_display_paths'] = [str(p) for p in owned_paths if p.exists()]
        result['cleanup'] = not runtime.exists() and not result['remaining_pids'] and not result['remaining_owned_display_paths']
        result['source_sha256_end'] = source_hashes()
        result['sources_unchanged'] = result['source_sha256'] == result['source_sha256_end']
        result['reference_processes_unchanged'] = result['reference_process_start'] == reference_processes()
        result['fixture_binary_unchanged'] = digest(binary) == build_info['sha256']
        result['core_binary_unchanged'] = digest(core_binary) == result.get('compositor_build', {}).get('sha256')
        result['passed'] &= all(result[k] for k in ['cleanup', 'sources_unchanged', 'reference_processes_unchanged',
                                                   'fixture_binary_unchanged', 'core_binary_unchanged'])
        (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(json.dumps({'directory': str(run), 'passed': result['passed'], 'checks': len(result['checks']),
                          'cleanup': result['cleanup'], 'sources_unchanged': result['sources_unchanged']}, indent=2))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
