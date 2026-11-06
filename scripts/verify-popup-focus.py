#!/usr/bin/env python3
"""Native Shell popup focus contracts, without Qt or the reference desktop.

Three separate fixture PIDs own A, B, and the authenticated Shell. Popup close
commands acknowledge wl_display.sync; the next XTest key is injected directly,
without waiting for the control model's active-window state. This observes the
new build's contract, not a deterministic reproduction of the old same-dispatch
race: a sync reply can also be flushed after the normal event-loop cleanup.
"""
import argparse
import ctypes
import hashlib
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


def digest(path):
    with Path(path).open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return {}


def wait(check, description, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(.002)
    raise AssertionError('Timed out: ' + description)


def reference_processes():
    result = {}
    for pid in [4011, 4870]:
        path = Path(f'/proc/{pid}/stat')
        result[str(pid)] = path.read_text().rsplit(') ', 1)[1].split()[19] if path.exists() else None
    return result


def build_client(build):
    build.mkdir(parents=True, exist_ok=False, mode=0o700)
    scanner = ROOT / '.local/sysroot/usr/bin/wayland-scanner'
    protocol = ROOT / '.local/qt-sdk/share/qt6/wayland/protocols/xdg-shell/xdg-shell.xml'
    for mode, name in [('client-header', 'xdg-shell-client.h'), ('private-code', 'xdg-shell.c')]:
        subprocess.run([str(scanner), mode, str(protocol), str(build / name)], check=True)
    binary = build / 'popup-focus-protocol'
    subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-I' + str(ROOT / '.local/sysroot/usr/include'), '-I' + str(build),
                    str(ROOT / 'tests/clients/popup_focus_protocol.c'), str(build / 'xdg-shell.c'),
                    '-l:libwayland-client.so.0', '-o', str(binary)], check=True)
    metadata = {'binary': str(binary), 'sha256': digest(binary),
                'protocol_sha256': digest(protocol), 'scanner_sha256': digest(scanner)}
    (build / 'build.json').write_text(json.dumps(metadata, indent=2) + '\n')
    return binary, metadata


class Input:
    def __init__(self, display, authority):
        self.xlib = ctypes.CDLL('libX11.so.6')
        self.xtst = ctypes.CDLL('libXtst.so.6')
        self.xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.xlib.XOpenDisplay.restype = ctypes.c_void_p
        self.xlib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self.xlib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.xlib.XStringToKeysym.argtypes = [ctypes.c_char_p]
        self.xlib.XStringToKeysym.restype = ctypes.c_ulong
        self.xlib.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self.xlib.XKeysymToKeycode.restype = ctypes.c_ubyte
        self.xlib.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        self.xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        self.xtst.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        self.xtst.XTestFakeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
        old = os.environ.get('XAUTHORITY')
        os.environ['XAUTHORITY'] = str(authority)
        try:
            self.display = self.xlib.XOpenDisplay(display.encode())
        finally:
            if old is None:
                os.environ.pop('XAUTHORITY', None)
            else:
                os.environ['XAUTHORITY'] = old
        if not self.display:
            raise RuntimeError('Cannot open private X display')

    def focus(self, window):
        self.xlib.XSetInputFocus(self.display, window, 1, 0)
        self.xlib.XSync(self.display, 0)

    def key(self, name):
        code = self.xlib.XKeysymToKeycode(self.display, self.xlib.XStringToKeysym(name.encode()))
        if not code:
            raise ValueError(name)
        started = time.monotonic_ns()
        for pressed in [1, 0]:
            if not self.xtst.XTestFakeKeyEvent(self.display, code, pressed, 0):
                raise RuntimeError('XTest key injection failed')
        self.xlib.XSync(self.display, 0)
        return {'keysym': name, 'x11_keycode': code, 'evdev_keycode': code - 8,
                'injected_ns': started, 'xsync_ns': time.monotonic_ns()}

    def click(self, x, y):
        if not self.xtst.XTestFakeMotionEvent(self.display, -1, x, y, 0):
            raise RuntimeError('XTest pointer motion failed')
        for pressed in [1, 0]:
            if not self.xtst.XTestFakeButtonEvent(self.display, 1, pressed, 0):
                raise RuntimeError('XTest button failed')
        self.xlib.XSync(self.display, 0)

    def close(self):
        if self.display:
            self.xlib.XCloseDisplay(self.display)
            self.display = None


class Fixture:
    def __init__(self, binary, mode, env, run):
        self.mode = mode
        self.path = run / f'{mode}.json'
        self.seq = 0
        environment = dict(env, LUMA_POPUP_FOCUS_LOG=str(self.path),
                           LUMA_POPUP_FOCUS_EVENTS=str(run / f'{mode}-events.jsonl'),
                           WAYLAND_DEBUG='client')
        with (run / f'{mode}.log').open('xb') as log:
            self.process = subprocess.Popen([str(binary), mode], env=environment,
                                            stdin=subprocess.PIPE, stdout=log, stderr=log,
                                            start_new_session=True)

    def state(self):
        if self.process.poll() is not None:
            raise RuntimeError(f'{self.mode} exited {self.process.returncode}')
        return read_json(self.path)

    def command(self, line):
        self.seq += 1
        self.process.stdin.write((line + '\n').encode())
        self.process.stdin.flush()
        return wait(lambda: (state if (state := self.state()).get('sync_seq', -1) == self.seq else None),
                    self.mode + ' sync: ' + line)

    def close(self):
        if self.process.poll() is None:
            try:
                self.process.stdin.write(b'quit\n')
                self.process.stdin.flush()
                self.process.wait(timeout=3)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                stop(self.process)


def stop(process):
    if process and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--core', type=Path, default=ROOT / 'target/debug/luma-compositor')
    parser.add_argument('--expected-core-sha256')
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--build-only', action='store_true')
    args = parser.parse_args()
    run = (args.output_dir or ROOT / '.local/verification' /
           f"popup-focus-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}").resolve()
    build = ROOT / '.local' / ('build-' + run.name)
    binary, build_info = build_client(build)
    if args.build_only:
        print(json.dumps(build_info, indent=2))
        return 0
    core_binary = args.core.resolve()
    if args.expected_core_sha256 and digest(core_binary) != args.expected_core_sha256:
        raise RuntimeError('Core artifact differs from the requested freeze')
    run.mkdir(parents=True, exist_ok=False, mode=0o700)
    source_paths = [Path(__file__).resolve(), ROOT / 'tests/clients/popup_focus_protocol.c',
                    ROOT / 'scripts/control_client.py', ROOT / 'scripts/display_lease.py',
                    ROOT / 'scripts/env.sh', ROOT / 'Cargo.toml', ROOT / 'Cargo.lock',
                    ROOT / 'dependencies/smithay/source.json']
    source_paths += sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs'))
    source_paths += sorted((ROOT / 'dependencies/smithay').glob('*.patch'))
    source_hashes = lambda: {str(path.relative_to(ROOT)): digest(path) for path in source_paths}
    result = {'scope': __doc__, 'checks': [], 'source_sha256': source_hashes(),
              'fixture_build': build_info, 'reference_process_start': reference_processes(),
              'gpu_validation': False, 'ime_validation': False,
              'limitations': ['No old-build real failure is claimed; previous same-dispatch race was found statically.',
                              'Wayland sync proves request processing, but may itself follow end-of-loop cleanup.',
                              'Private raw fixture has no Qt, Fcitx, XWayland, actual Launcher UI or nested-depth stress.']}
    shutil.copy2(__file__, run / 'verification-script.py')
    shutil.copy2(ROOT / 'tests/clients/popup_focus_protocol.c', run / 'popup_focus_protocol.c')
    runtime = Path(tempfile.mkdtemp(prefix=f'luma-{os.getuid()}-popup-'))
    children, clients, owned_paths = [], [], {}
    lease = injection = control = None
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
            stat = path.stat()
            owned_paths[path] = (stat.st_dev, stat.st_ino, stat.st_uid)
        core = launch([str(core_binary)], 'compositor')

        def ready():
            if core.poll() is not None:
                raise RuntimeError(f'core exited {core.returncode}')
            return next((line.split()[1] for line in (run / 'compositor.log').read_text().splitlines()
                         if line.startswith('LUMA_READY ')), None)

        env['WAYLAND_DISPLAY'] = wait(ready, 'core startup', 20)
        actual_core = digest(f'/proc/{core.pid}/exe')
        assert actual_core == digest(core_binary)
        result['compositor_build'] = {'profile': 'debug', 'sha256': actual_core, 'pid': core.pid,
                                      'binary': str(core_binary), 'running_exe_verified': True}
        result['session'] = {'runtime': str(runtime), 'display': env['DISPLAY'],
                             'wayland_display': env['WAYLAND_DISPLAY'], 'xvfb_pid': xvfb.pid}
        host = subprocess.check_output(['xdotool', 'search', '--pid', str(core.pid), '--name', '^Luma Desktop$'],
                                       env=env, text=True).strip()
        assert host.isdecimal()
        injection = Input(env['DISPLAY'], env['XAUTHORITY'])
        injection.focus(int(host))
        control = ControlClient(runtime)
        for name in ['app-a', 'app-b', 'shell']:
            client = Fixture(binary, name, env, run)
            clients.append(client)
            wait(lambda: client.state().get('surfaces', [{}])[0].get('visible'), name + ' configured')
        a, b, shell = clients
        result['fixture_pids'] = {c.mode: c.process.pid for c in clients}
        result['running_fixture_sha256'] = {c.mode: digest(f'/proc/{c.process.pid}/exe') for c in clients}

        def window(client):
            return next((w for w in control.state()['state']['windows']
                         if w['title'] == 'Luma Popup Focus ' + client.mode and w['buffer']), None)

        for c in clients:
            wait(lambda: window(c), c.mode + ' mapped')
        identities = {c.mode: window(c)['id'] for c in clients}
        result['window_ids'] = identities
        roles = {c.mode: window(c)['role'] for c in clients}
        record('same-PID control registration trusts only the fixture Shell',
               shell.state()['registered_shell'] and roles == {'app-a': 'application', 'app-b': 'application', 'shell': 'shell'},
               pids=result['fixture_pids'], roles=roles)

        def states():
            return {c.mode: c.state() for c in clients}

        def counts(snapshot):
            return {name: [s['keys'] for s in value['surfaces']] for name, value in snapshot.items()}

        def activate(client):
            assert control.request('activate', window=identities[client.mode])['status'] == 'accepted'
            wait(lambda: client.state()['keyboard'] == 0, client.mode + ' keyboard enter')

        def key_to(client, surface, name='a', before=None, sync=None):
            previous = counts(before if before is not None else states())
            event = injection.key(name)
            result.setdefault('input_sequence', []).append(event)
            if sync is not None:
                event['close_sync_ns'] = sync['sync_ns']
                event['injection_after_sync_ns'] = event['injected_ns'] - sync['sync_ns']
            wait(lambda: counts(states()) != previous, 'first injected key delivery')
            after = states()
            expected = {mode: values.copy() for mode, values in previous.items()}
            expected[client.mode][surface] += 1
            assert counts(after) == expected, {'before': previous, 'after': counts(after), 'expected': expected}
            wait(lambda: client.state()['surfaces'][surface]['key_releases'] >= expected[client.mode][surface],
                 'paired key release')
            return {'input': event, 'before_keys': previous, 'after_keys': counts(states())}

        def open_parent(target):
            activate(target)
            w = window(shell)
            prior = shell.state()['surfaces'][0]['presses']
            injection.click(w['x'] + 16, w['y'] + 16)
            wait(lambda: shell.state()['surfaces'][0]['presses'] == prior + 1
                 and shell.state()['surfaces'][0]['releases'] == prior + 1, 'real Shell pointer serial')
            assert target.state()['keyboard'] == 0
            shell.command('open 1 0')
            wait(lambda: shell.state()['keyboard'] == 1 and shell.state()['surfaces'][1]['visible'], 'parent popup enter')

        activate(a)
        record('application A receives calibrated real keyboard input', **key_to(a, 0))
        open_parent(a)
        record('trusted Shell parent popup borrows actual application focus', **key_to(shell, 1, 'p'))
        shell.command('open 2 1')
        wait(lambda: shell.state()['keyboard'] == 2 and shell.state()['surfaces'][2]['visible'], 'nested child enter')
        record('nested child popup receives the keyboard grab', **key_to(shell, 2, 'c'))
        before = states()
        closed = shell.command('close 2')
        # Same client ordering: parent's keyboard.enter must precede this sync.
        record('destroying only the child restores parent focus by its protocol sync', closed['keyboard'] == 1,
               sync_state=closed, **key_to(shell, 1, 'd', before, closed))
        before = states()
        closed = shell.command('close 1')
        record('first real key after parent destroy sync returns only to A',
               sync_state=closed, **key_to(a, 0, 'e', before, closed))

        open_parent(a)
        activate(b)
        closed = shell.command('close 1')
        record('explicit B activation replaces the popup return intention', **key_to(b, 0, 'f', sync=closed))

        open_parent(a)
        assert control.request('minimize', window=identities[a.mode])['status'] == 'accepted'
        before = states()
        closed = shell.command('close 1')
        record('minimized source is not restored by natural popup closure',
               window(a)['minimized'], **key_to(shell, 0, 'g', before, closed))

        open_parent(a)
        a.command('close 0')
        before = states()
        closed = shell.command('close 1')
        record('destroyed source is not revived by natural popup closure',
               not a.state()['surfaces'][0]['created'], **key_to(shell, 0, 'h', before, closed))

        open_parent(b)
        shell.command('revoke')
        wait(lambda: not control.state()['state']['shell_connected'], 'Shell control revocation')
        before = states()
        closed = shell.command('close 1')
        record('revoked Shell registration discards its old return intention',
               not shell.state()['registered_shell'], **key_to(shell, 0, 'i', before, closed))
        metrics = control.request('metrics')
        record('all real key pairs and pointer grabs are drained',
               metrics['keyboard_pressed_count'] == 0 and metrics['pointer_buttons_pressed'] == 0
               and not metrics['pointer_grabbed'], metrics=metrics)
        result['passed'] = True
    except BaseException:
        result['passed'] = False
        result['exception'] = traceback.format_exc()
        print(result['exception'], flush=True)
    finally:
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
        result['passed'] &= result['cleanup'] and result['sources_unchanged'] and result['reference_processes_unchanged']
        (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(json.dumps({'directory': str(run), 'passed': result['passed'], 'checks': len(result['checks']),
                          'cleanup': result['cleanup'], 'sources_unchanged': result['sources_unchanged']}, indent=2))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
