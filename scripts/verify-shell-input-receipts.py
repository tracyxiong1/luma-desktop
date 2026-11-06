#!/usr/bin/env python3
"""Real native Shell receipt issuance on a private Xvfb/winit/Wayland session.

The C client owns both its Wayland connection and authenticated Shell control
socket. Metadata and standard input callbacks share a Wayland queue. This does
not verify Qt propagation, remote leases, IME virtual input or action enforcement.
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
    binary = build / 'shell-input-protocol'
    command = ['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
               '-I' + str(ROOT / '.local/sysroot/usr/include'), '-I' + str(build),
               str(ROOT / 'tests/clients/shell_input_protocol.c'),
               *[str(build / (name + '.c')) for name in protocols],
               '-l:libwayland-client.so.0', '-o', str(binary)]
    completed = subprocess.run(command, capture_output=True, text=True)
    (build / 'build.log').write_text(completed.stdout + completed.stderr)
    completed.check_returncode()
    info = {'binary': str(binary), 'sha256': digest(binary), 'command': command,
            'protocol_sha256': {str(p): digest(p) for p in protocols.values()},
            'scanner_sha256': digest(scanner), 'source_sha256': digest(ROOT / 'tests/clients/shell_input_protocol.c')}
    (build / 'build.json').write_text(json.dumps(info, indent=2) + '\n')
    return binary, info


class Input(_helpers.Input):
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
        environment = dict(env, LUMA_SHELL_INPUT_LOG=str(self.path),
                           LUMA_SHELL_INPUT_EVENTS=str(self.events_path), WAYLAND_DEBUG='client')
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
    args = parser.parse_args()
    run = (args.output_dir or ROOT / '.local/verification' /
           f"shell-input-receipts-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}").resolve()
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
    sources = [Path(__file__).resolve(), ROOT / 'tests/clients/shell_input_protocol.c',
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
              'remote_validation': False, 'action_enforcement_validation': False,
              'limitations': ['Raw native probe has no Qt, Fcitx, XWayland or actual Shell UI.',
                              'Real core seat capability replacement is not exercised; client devices are released and recreated.',
                              'No action consumes receipts in this slice; these checks cannot close the remote delayed-action issue.',
                              'No TTL expiry, resource-cap or receipt-counter-overflow runtime stress is claimed.']}
    shutil.copy2(__file__, run / 'verification-script.py')
    shutil.copy2(ROOT / 'tests/clients/shell_input_protocol.c', run / 'shell_input_protocol.c')
    shutil.copy2(ROOT / 'protocols/luma-shell-input-v1.xml', run / 'luma-shell-input-v1.xml')
    if build_source:
        shutil.copy2(args.core_source_manifest, run / 'declared-core-source.json')
        result['workspace_differs_from_declared_build'] = [
            name for name, expected in build_source['source_sha256'].items()
            if name in result['source_sha256'] and result['source_sha256'][name] != expected]
    runtime = Path(tempfile.mkdtemp(prefix=f'luma-{os.getuid()}-receipt-'))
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
        for name in ['app', 'shell']:
            client = Fixture(binary, name, env, run); clients.append(client)
            wait(lambda: client.state().get('configured'), name + ' configured')
        app, shell = clients
        result['fixture_pids'] = {c.mode: c.process.pid for c in clients}
        result['running_fixture_sha256'] = {c.mode: digest(f'/proc/{c.process.pid}/exe') for c in clients}

        def window(client):
            return next((w for w in control.state()['state']['windows']
                         if w['title'] == 'Luma Shell Input ' + client.mode and w['buffer']), None)

        identities = {c.mode: wait(lambda: window(c), c.mode + ' mapped')['id'] for c in clients}
        result['window_ids'] = identities

        def activate(client):
            assert control.request('activate', window=identities[client.mode])['status'] == 'accepted'
            wait(lambda: client.state()['keyboard_focus'] == client.state()['surface'], client.mode + ' keyboard enter')

        def metrics():
            return control.request('metrics')

        def key_pair(client, name, receipt_expected):
            before = client.state()
            event = injection.key(name)
            result.setdefault('input_sequence', []).append(event)
            wait(lambda: client.state()['key_releases'] == before['key_releases'] + 1, client.mode + ' key pair')
            client.command('sync')
            events = client.events(before['event_count'])
            return {'input': event, 'events': events,
                    'actual': matched_pair(events, 'key', event['evdev_keycode'], receipt_expected)}

        activate(shell)
        record('bound feeds before Shell registration carry no authority',
               metrics()['shell_registration'] is None, **key_pair(shell, 'a', False))
        unknown_before = shell.state()
        unknown_down = injection.key_state('Super_L', True); held_keys.add('Super_L')
        result.setdefault('input_sequence', []).append(unknown_down)
        unknown_queued = wait(lambda: (m if (m := metrics())['system_keys']['pending_prefix'] == 1 else None),
                              'unregistered physical Super is buffered')
        assert shell.state()['keys'] == unknown_before['keys']
        shell.command('register')
        registration = metrics()['shell_registration']
        record('actual same-PID control owner registers the Shell generation',
               registration['pid'] == shell.process.pid and
               str(registration['generation']) == shell.state()['shell_generation'] and
               window(shell)['role'] == 'shell' and window(app)['role'] == 'application', registration=registration)
        fresh = injection.key('z'); result['input_sequence'].append(fresh)
        wait(lambda: shell.state()['key_releases'] == unknown_before['key_releases'] + 1, 'new ordinary key flushes pre-registration prefix')
        unknown_up = injection.key_state('Super_L', False); held_keys.remove('Super_L')
        result['input_sequence'].append(unknown_up)
        wait(lambda: shell.state()['key_releases'] == unknown_before['key_releases'] + 2, 'pre-registration Super physical release')
        shell.command('sync')
        events = shell.events(unknown_before['event_count'])
        actual = [e for e in events if e['event'] == 'key']
        old_press = [e for e in actual if e['code'] == unknown_down['evdev_keycode'] and e['state'] == 1]
        fresh_events = [e for e in actual if e['code'] == fresh['evdev_keycode']]
        record('physical input queued before registration never acquires the new Shell identity',
               len(actual) == 4 and len(old_press) == 1 and old_press[0]['receipt'] is None and
               len(fresh_events) == 2 and all(e['receipt'] for e in fresh_events),
               queued_metrics=unknown_queued, events=events)
        activate(shell)
        record('real Shell key press and release each have exact preceding metadata', **key_pair(shell, 'b', True))
        before = shell.state(); w = window(shell)
        injected_ns = time.monotonic_ns()
        injection.click(w['x'] + 16, w['y'] + 16)
        wait(lambda: shell.state()['button_releases'] == before['button_releases'] + 1, 'Shell pointer pair')
        shell.command('sync')
        events = shell.events(before['event_count'])
        record('real Shell pointer press and release each have exact preceding metadata',
               actual=matched_pair(events, 'button', 272, True), events=events,
               injection={'x': w['x'] + 16, 'y': w['y'] + 16, 'injected_ns': injected_ns})
        activate(app)
        old_receipts = app.state()['receipts']
        proof = key_pair(app, 'c', False)
        record('ordinary client with its own feeds receives no Shell receipts',
               app.state()['receipts'] == old_receipts == 0, **proof)
        activate(shell)
        before_metrics = metrics()['shell_input']
        shell.command('feeds_off')
        after_metrics = metrics()['shell_input']
        proof = key_pair(shell, 'd', False)
        record('destroyed feeds revoke their receipts and stop signing input',
               after_metrics['feeds'] == 2 and after_metrics['pending_receipts'] == 0 and
               after_metrics['revoked'] > before_metrics['revoked'],
               before=before_metrics, after=after_metrics, **proof)
        shell.command('feeds_on')
        record('rebound feeds sign new actual input with monotonically newer receipts',
               metrics()['shell_input']['feeds'] == 4, **key_pair(shell, 'e', True))
        shell.command('devices_off')
        after_metrics = metrics()['shell_input']
        record('released original devices invalidate still-live feeds and outstanding receipts',
               after_metrics['feeds'] == 2 and after_metrics['pending_receipts'] == 0, metrics=after_metrics)
        shell.command('feeds_off'); shell.command('devices_on'); shell.command('feeds_on')
        activate(shell)
        record('recreated client devices and feeds resume exact input metadata',
               metrics()['shell_input']['feeds'] == 4, **key_pair(shell, 'f', True))

        # Shell EOF explicitly cancels the held prefix. Observe that state and
        # drain its actual release before testing fresh input on the new peer.
        before = shell.state()
        event = injection.key_state('Super_L', True); held_keys.add('Super_L')
        result.setdefault('input_sequence', []).append(event)
        queued = wait(lambda: (m if (m := metrics())['system_keys']['pending_prefix'] == 1 else None),
                      'physical Super is buffered before role revocation')
        assert shell.state()['keys'] == before['keys']
        old_generation = registration['generation']
        shell.command('revoke')
        revoked = wait(lambda: (m if (m := metrics())['shell_registration'] is None else None), 'Shell owner EOF')
        assert revoked['shell_input']['pending_receipts'] == 0
        assert revoked['system_keys']['pending_prefix'] == 0 and revoked['system_keys']['gesture']
        shell.command('register')
        new_registration = metrics()['shell_registration']
        assert new_registration['generation'] > old_generation
        assert new_registration['peer_id'] != registration['peer_id']
        released = injection.key_state('Super_L', False); held_keys.remove('Super_L')
        result['input_sequence'].append(released)
        drained = wait(lambda: (m if (m := metrics())['system_keys']['physical_keys'] == 0 and
                               not m['system_keys']['gesture'] else None), 'canceled Super physical release drained')
        shell.command('sync')
        events = shell.events(before['event_count'])
        actual = [e for e in events if e['event'] == 'key']
        assert not actual and drained['shell_input']['pending_receipts'] == 0, events
        proof = key_pair(shell, 'g', True)
        record('owner EOF revokes receipts and queued prefix; new peer signs only fresh input',
               metrics()['shell_input']['last']['shell_generation'] == str(new_registration['generation']),
               queued_metrics=queued, revoked_metrics=revoked, drained_metrics=drained,
               new_registration=new_registration, canceled_prefix_events=events, **proof)

        before = shell.state()
        down = injection.key_state('h', True); held_keys.add('h')
        result['input_sequence'].append(down)
        wait(lambda: shell.state()['keys'] == before['keys'] + 1, 'real held key reaches Shell')
        held_metrics = metrics()
        assert held_metrics['keyboard_pressed_count'] == 1
        before_blur = shell.state()
        blur_ns = time.monotonic_ns()
        injection.focus(injection.root_window())
        wait(lambda: shell.state()['key_releases'] == before['key_releases'] + 1, 'host blur synthetic release')
        shell.command('sync')
        events = shell.events(before['event_count'])
        actual = [e for e in events if e['event'] == 'key' and e['code'] == down['evdev_keycode']]
        cleared = metrics()
        record('host focus-loss cleanup release has no new receipt and clears seat state',
               len(actual) == 2 and actual[0]['receipt'] is not None and actual[1]['receipt'] is None and
               shell.state()['receipts'] == before_blur['receipts'] and
               cleared['keyboard_pressed_count'] == cleared['keyboard_forwarded_pressed_count'] == 0,
               blur_ns=blur_ns, events=events, held_metrics=held_metrics, cleared_metrics=cleared)
        # Release only on this test's private X server while its core is unfocused.
        injection.key_state('h', False); held_keys.remove('h')
        injection.focus(int(host))
        activate(shell)
        record('fresh input after host blur still obtains its own exact receipt', **key_pair(shell, 'i', True))

        duplicate = Fixture(binary, 'duplicate', env, run); clients.append(duplicate)
        wait(lambda: duplicate.state().get('configured'), 'duplicate-feed peer mapped')
        result['fixture_pids']['duplicate'] = duplicate.process.pid
        result['running_fixture_sha256']['duplicate'] = digest(f'/proc/{duplicate.process.pid}/exe')
        duplicate.send('duplicate_keyboard')
        duplicate.process.wait(timeout=8)
        terminal = read_json(duplicate.path)
        record('a duplicate live feed is rejected on only the offending connection',
               duplicate.process.returncode != 0 and terminal['protocol_error'] == 1 and
               terminal['protocol_interface'] == 'luma_shell_input_manager_v1' and core.poll() is None,
               process_exit=duplicate.process.returncode, terminal_state=terminal)
        activate(shell)
        proof = key_pair(shell, 'j', True)
        all_receipts = [int(e['receipt']) for e in shell.events() if e['event'].startswith('receipt_')]
        final = metrics()
        record('offending peer cleanup preserves Shell input and all real input states are drained',
               all(a < b for a, b in zip(all_receipts, all_receipts[1:])) and
               shell.state()['mismatched'] == 0 and final['shell_input']['feeds'] == 4 and
               final['keyboard_pressed_count'] == final['keyboard_forwarded_pressed_count'] == 0 and
               final['pointer_buttons_pressed'] == final['pointer_internal_pressed_count'] == 0 and
               final['shell_input']['action_enforcement'] is False,
               metrics=final, receipt_ids=[str(v) for v in all_receipts], **proof)

        # Smithay v4 keyboards use a tempfile for keymap delivery. A resource
        # exists even when that initialization fails; a feed must not treat its
        # stored handle alone as proof that it receives standard key events.
        shell.command('revoke')
        wait(lambda: metrics()['shell_registration'] is None, 'previous Shell role released')
        fault = Fixture(binary, 'keymap-failure', env, run); clients.append(fault)
        wait(lambda: fault.state().get('configured'), 'keymap-failure peer mapped')
        identities[fault.mode] = wait(lambda: window(fault), 'keymap-failure window')['id']
        result['fixture_pids'][fault.mode] = fault.process.pid
        result['running_fixture_sha256'][fault.mode] = digest(f'/proc/{fault.process.pid}/exe')
        fault.command('register'); activate(fault)
        calibration = key_pair(fault, 'k', True)
        fault.command('feeds_off'); fault.command('devices_off')
        before = fault.state()
        runtime_mode = runtime.stat().st_mode & 0o777
        restricted_ns = time.monotonic_ns()
        try:
            runtime.chmod(0o500)
            after = fault.command('devices_on')
        finally:
            runtime.chmod(runtime_mode)
        restored_ns = time.monotonic_ns()
        keymap_error = [line for line in (run / 'compositor.log').read_text().splitlines()
                        if 'Failed write keymap to client' in line]
        assert after['keymaps'] == before['keymaps'] and keymap_error, (before, after, keymap_error)
        assert after['keyboard'] and after['keyboard_focus'] == 0
        fault.send('feeds_on')
        wait(lambda: fault.process.poll() is not None or read_json(fault.path).get('sync_seq') == fault.seq,
             'invalid-keyboard feed processing')
        evidence = dict(calibration=calibration, before_recreate=before, after_recreate=after,
                        permission_fault={'owned_runtime': str(runtime), 'original_mode': oct(runtime_mode),
                                          'restricted_mode': '0o500', 'restored_mode': oct(runtime.stat().st_mode & 0o777),
                                          'restricted_ns': restricted_ns, 'restored_ns': restored_ns},
                        keymap_error_lines=keymap_error)
        if fault.process.poll() is None:
            # Preserve the old-build counterexample: real metadata arrives, yet
            # there is no wl_keyboard.key for this uninitialized device.
            before_input = fault.state()
            injected = injection.key('l'); result['input_sequence'].append(injected)
            wait(lambda: fault.state()['receipts'] >= before_input['receipts'] + 2,
                 'old build emits orphan metadata')
            fault.command('sync')
            observed = fault.events(before_input['event_count'])
            evidence.update(accepted_bad_feed=True, input=injected, events=observed, after_input=fault.state(),
                            orphan_metadata=[e for e in observed if e['event'] == 'receipt_key'],
                            actual_keys=[e for e in observed if e['event'] == 'key'])
            record('keymap initialization failure cannot bind a receipt feed', False, **evidence)
        terminal = read_json(fault.path)
        record('keymap initialization failure cannot bind a receipt feed',
               terminal['protocol_error'] == 0 and terminal['protocol_interface'] == 'luma_shell_input_manager_v1'
               and fault.process.returncode != 0 and core.poll() is None,
               process_exit=fault.process.returncode, terminal_state=terminal, **evidence)
        wait(lambda: metrics()['shell_registration'] is None, 'failed-device peer EOF')
        recovery = Fixture(binary, 'recovery', env, run); clients.append(recovery)
        wait(lambda: recovery.state().get('configured'), 'recovery peer mapped')
        identities[recovery.mode] = wait(lambda: window(recovery), 'recovery window')['id']
        result['fixture_pids'][recovery.mode] = recovery.process.pid
        result['running_fixture_sha256'][recovery.mode] = digest(f'/proc/{recovery.process.pid}/exe')
        recovery.command('register'); activate(recovery)
        proof = key_pair(recovery, 'm', True)
        final = metrics()
        record('fresh Shell and real input recover after the failed keyboard peer is isolated',
               final['shell_registration']['pid'] == recovery.process.pid and
               final['keyboard_pressed_count'] == final['keyboard_forwarded_pressed_count'] == 0 and
               final['pointer_buttons_pressed'] == final['pointer_internal_pressed_count'] == 0,
               metrics=final, **proof)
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
