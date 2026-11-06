#!/usr/bin/env python3
"""Native core remote-input lease contracts on owned Xvfb displays.

This uses real XTest host input and native Wayland event observers. It does not
connect an exporter/gateway, run Fcitx, or claim browser/IME end-to-end coverage.
A terminal marker observed by the core is an input-stream ordering checkpoint;
client wl_display.sync subsequently collects delivery, not a same-dispatch proof.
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
INPUT_EVENTS = {'key', 'keyboard_enter', 'keyboard_leave', 'modifiers',
                'button', 'motion', 'axis', 'pointer_enter', 'pointer_leave'}


def digest(path):
    with Path(path).open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return {}


def wait(predicate, description, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.005)
    raise AssertionError('Timed out: ' + description)


def process_identity(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
        return {'pid': pid, 'start_ticks': fields[19]}
    except FileNotFoundError:
        return None


def build_client(directory):
    directory.mkdir(parents=True, mode=0o700)
    scanner = ROOT / '.local/sysroot/usr/bin/wayland-scanner'
    protocol = ROOT / '.local/qt-sdk/share/qt6/wayland/protocols/xdg-shell/xdg-shell.xml'
    commands = []
    for mode, name in [('client-header', 'xdg-shell-client.h'), ('private-code', 'xdg-shell.c')]:
        commands.append([str(scanner), mode, str(protocol), str(directory / name)])
    binary = directory / 'remote-input-protocol'
    commands.append(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                     '-I' + str(ROOT / '.local/sysroot/usr/include'), '-I' + str(directory),
                     str(ROOT / 'tests/clients/remote_input_protocol.c'), str(directory / 'xdg-shell.c'),
                     '-l:libwayland-client.so.0', '-o', str(binary)])
    with (directory / 'build.log').open('w') as log:
        for command in commands:
            log.write(json.dumps(command) + '\n'); log.flush()
            subprocess.run(command, check=True, stdout=log, stderr=log)
    metadata = {'binary': str(binary), 'sha256': digest(binary), 'commands': commands,
                'protocol_sha256': digest(protocol), 'scanner_sha256': digest(scanner)}
    (directory / 'build.json').write_text(json.dumps(metadata, indent=2) + '\n')
    return binary, metadata


class Input:
    def __init__(self, display, authority, record):
        self.record = record
        self.xlib = ctypes.CDLL('libX11.so.6')
        self.xtst = ctypes.CDLL('libXtst.so.6')
        pointer = ctypes.c_void_p
        self.xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.xlib.XOpenDisplay.restype = pointer
        self.xlib.XCloseDisplay.argtypes = [pointer]
        self.xlib.XSync.argtypes = [pointer, ctypes.c_int]
        self.xlib.XStringToKeysym.argtypes = [ctypes.c_char_p]
        self.xlib.XStringToKeysym.restype = ctypes.c_ulong
        self.xlib.XKeysymToKeycode.argtypes = [pointer, ctypes.c_ulong]
        self.xlib.XKeysymToKeycode.restype = ctypes.c_ubyte
        self.xlib.XSetInputFocus.argtypes = [pointer, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        self.xlib.XQueryKeymap.argtypes = [pointer, ctypes.c_void_p]
        self.xtst.XTestFakeKeyEvent.argtypes = [pointer, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        self.xtst.XTestFakeButtonEvent.argtypes = [pointer, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        self.xtst.XTestFakeMotionEvent.argtypes = [pointer, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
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
            raise RuntimeError('Cannot open owned X display')
        self.held_keys = set()
        self.held_buttons = set()

    def focus(self, window):
        self.xlib.XSetInputFocus(self.display, window, 1, 0)
        self.xlib.XSync(self.display, 0)

    def code(self, name):
        code = self.xlib.XKeysymToKeycode(self.display, self.xlib.XStringToKeysym(name.encode()))
        if not code:
            raise ValueError('No X keycode for ' + name)
        return code

    def raw_key(self, code, down):
        if not self.xtst.XTestFakeKeyEvent(self.display, code, int(down), 0):
            raise RuntimeError('XTest key rejected')
        if down:
            self.held_keys.add(code)
        else:
            self.held_keys.discard(code)
        self.xlib.XSync(self.display, 0)
        self.record('host_key', x11_keycode=code, evdev_keycode=code - 8, down=bool(down))

    def key(self, name, down=None):
        code = self.code(name)
        for state in (True, False) if down is None else (down,):
            self.raw_key(code, state)
        return code - 8

    def motion(self, x, y):
        if not self.xtst.XTestFakeMotionEvent(self.display, -1, int(x), int(y), 0):
            raise RuntimeError('XTest motion rejected')
        self.xlib.XSync(self.display, 0)
        self.record('host_motion', x=int(x), y=int(y))

    def button(self, number=1, down=None):
        for state in (True, False) if down is None else (down,):
            if not self.xtst.XTestFakeButtonEvent(self.display, number, int(state), 0):
                raise RuntimeError('XTest button rejected')
            if state:
                self.held_buttons.add(number)
            else:
                self.held_buttons.discard(number)
            self.xlib.XSync(self.display, 0)
            self.record('host_button', button=number, down=bool(state))

    def held(self):
        keys = (ctypes.c_ubyte * 32)()
        self.xlib.XQueryKeymap(self.display, keys)
        return [key for key in range(8, 256) if keys[key // 8] & (1 << (key % 8))]

    def close(self):
        if self.display:
            for code in list(self.held_keys):
                self.raw_key(code, False)
            for number in list(self.held_buttons):
                self.button(number, False)
            self.xlib.XCloseDisplay(self.display)
            self.display = None


class Fixture:
    def __init__(self, binary, mode, environment, directory):
        self.mode = mode
        self.path = directory / (mode + '.json')
        self.events_path = directory / (mode + '-events.jsonl')
        self.sequence = 0
        environment = dict(environment, LUMA_REMOTE_INPUT_LOG=str(self.path),
                           LUMA_REMOTE_INPUT_EVENTS=str(self.events_path), WAYLAND_DEBUG='client')
        if mode != 'shell':
            environment.pop('LUMA_CONTROL_TOKEN', None)
        with (directory / (mode + '.log')).open('xb') as log:
            self.process = subprocess.Popen([str(binary), mode], env=environment, stdin=subprocess.PIPE,
                                            stdout=log, stderr=log, start_new_session=True)

    def state(self):
        if self.process.poll() is not None:
            raise RuntimeError(f'{self.mode} exited {self.process.returncode}')
        return read_json(self.path)

    def sync(self):
        self.sequence += 1
        self.process.stdin.write(b'sync\n'); self.process.stdin.flush()
        return wait(lambda: (value if (value := self.state()).get('sync_seq') == self.sequence else None),
                    self.mode + ' protocol sync')

    def events(self):
        return [json.loads(line) for line in self.events_path.read_text().splitlines() if line]

    def close(self):
        if self.process.poll() is None:
            try:
                self.process.stdin.write(b'quit\n'); self.process.stdin.flush()
                self.process.wait(timeout=3)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                stop(self.process)


def stop(process):
    if process and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill(); process.wait(timeout=3)


class Session:
    def __init__(self, directory, core, fixture, result):
        self.directory, self.core_binary, self.fixture_binary, self.result = directory, core, fixture, result
        directory.mkdir(mode=0o700)
        self.runtime = Path(tempfile.mkdtemp(prefix=f'luma-{os.getuid()}-remote-input-'))
        self.children, self.clients, self.connections = [], [], []
        self.paths = {}
        self.lease = self.injection = self.observer = None
        self.source = secrets.token_hex(16)
        self.environment = dict(os.environ)
        for name in list(self.environment):
            if name.startswith(('LUMA_', 'DBUS_', 'AT_SPI_')) or name in ('WAYLAND_DISPLAY', 'DISPLAY', 'XAUTHORITY', 'SESSION_MANAGER'):
                self.environment.pop(name, None)
        self.environment.update(XDG_RUNTIME_DIR=str(self.runtime), XDG_CONFIG_HOME=str(directory / 'config'),
                                XDG_DATA_HOME=str(directory / 'data'), XDG_CACHE_HOME=str(directory / 'cache'),
                                LIBGL_ALWAYS_SOFTWARE='1', WINIT_UNIX_BACKEND='x11', RUST_LOG='info',
                                LUMA_REMOTE_INPUT_SOURCE=self.source,
                                LD_LIBRARY_PATH=str(ROOT / '.local/sysroot/usr/lib/x86_64-linux-gnu') + ':' + self.environment.get('LD_LIBRARY_PATH', ''))

    def event(self, name, **values):
        with (self.directory / 'operations.jsonl').open('a') as log:
            log.write(json.dumps(dict(event=name, monotonic_ns=time.monotonic_ns(), **values)) + '\n')

    def launch(self, argv, name, pass_fds=()):
        with (self.directory / (name + '.log')).open('xb') as log:
            process = subprocess.Popen(argv, cwd=ROOT, env=self.environment, stdout=log, stderr=log,
                                       start_new_session=True, pass_fds=pass_fds)
        self.children.append(process)
        return process

    def start(self):
        token = secrets.token_urlsafe(32)
        (self.runtime / 'control.token').write_text(token); (self.runtime / 'control.token').chmod(0o600)
        self.environment['LUMA_CONTROL_TOKEN'] = token
        self.lease = DisplayLease(100, 200)
        self.environment.update(DISPLAY=f':{self.lease.number}', XAUTHORITY=str(self.directory / 'Xauthority'))
        subprocess.run(['xauth', '-f', self.environment['XAUTHORITY'], 'add', self.environment['DISPLAY'],
                        '.', secrets.token_hex(16)], check=True, capture_output=True)
        xvfb = self.launch(['Xvfb', self.environment['DISPLAY'], '-screen', '0', '1280x800x24', '-nolisten', 'tcp',
                           '-auth', self.environment['XAUTHORITY'], '-noreset'], 'xvfb', (self.lease.fd,))
        wait_xserver(xvfb, self.lease.number)
        for path in (Path(f'/tmp/.X11-unix/X{self.lease.number}'), Path(f'/tmp/.X{self.lease.number}-lock')):
            info = path.stat(); self.paths[path] = (info.st_dev, info.st_ino, info.st_uid)
        subprocess.run(['xmodmap', '-e', 'keycode 201 = F23'], env=self.environment, check=True, capture_output=True)
        core = self.launch([str(self.core_binary)], 'compositor')
        def ready():
            if core.poll() is not None:
                raise RuntimeError('core exited before startup')
            return next((line.split()[1] for line in (self.directory / 'compositor.log').read_text().splitlines()
                         if line.startswith('LUMA_READY ')), None)
        self.environment['WAYLAND_DISPLAY'] = wait(ready, 'private raw core startup', 20)
        running = digest(f'/proc/{core.pid}/exe')
        assert running == digest(self.core_binary)
        self.result.update(source_epoch=self.source, display=self.environment['DISPLAY'], runtime=str(self.runtime),
                           core_pid=core.pid, core_sha256=running, core_identity=process_identity(core.pid))
        host = subprocess.check_output(['xdotool', 'search', '--pid', str(core.pid), '--name', '^Luma Desktop$'],
                                       env=self.environment, text=True).strip()
        assert host.isdecimal()
        self.injection = Input(self.environment['DISPLAY'], self.environment['XAUTHORITY'], self.event)
        self.injection.focus(int(host))
        assert self.injection.code('F23') == 201
        self.observer = self.connect()
        initial = self.status()
        assert initial['enabled'] and initial['source_epoch'] == self.source
        assert initial['phase'] == 'fenced' and initial['terminal_count'] == 0 and not initial['allows_input']
        for mode in ('app-a', 'app-b', 'shell'):
            client = Fixture(self.fixture_binary, mode, self.environment, self.directory)
            self.clients.append(client)
            wait(lambda: client.state().get('visible'), mode + ' native map')
        for client in self.clients:
            wait(lambda: self.window(client), client.mode + ' compositor map')
        self.a, self.b, self.shell = self.clients
        assert self.window(self.shell)['role'] == 'shell'
        assert self.shell.state()['registered_shell']
        self.result['fixture_identities'] = {client.mode: dict(process_identity(client.process.pid),
                                                             running_exe_sha256=digest(f'/proc/{client.process.pid}/exe')) for client in self.clients}
        self.collect()
        self.event('session_ready', remote_input=initial)

    def connect(self):
        peer = ControlClient(self.runtime)
        self.connections.append(peer)
        return peer

    def request(self, peer, command, **values):
        reply = peer.request(command, **values)
        self.event('control', command=command, values=values, reply=reply)
        return reply

    def status(self):
        reply = self.observer.request('remote_input_status')
        assert reply['status'] == 'accepted'
        return reply['remote_input']

    def phase(self, name, count=None):
        return wait(lambda: (value if (value := self.status())['phase'] == name and
                            (count is None or value['terminal_count'] == count) else None),
                    'remote input ' + name)

    def window(self, client):
        return next((window for window in self.observer.state()['state']['windows']
                     if window['pid'] == client.process.pid and window['buffer']), None)

    def activate(self, client):
        assert self.observer.request('activate', window=self.window(client)['id'])['status'] == 'accepted'
        wait(lambda: client.state()['focused'], 'native focus ' + client.mode)

    def collect(self):
        for client in self.clients:
            client.sync()
        return {client.mode: client.events() for client in self.clients}

    def mark(self, name):
        events = self.collect()
        data = {'remote_input': self.status(), 'state': self.observer.state()['state'],
                'metrics': self.observer.request('metrics'), 'clients': {c.mode: c.state() for c in self.clients},
                'event_counts': {mode: len(rows) for mode, rows in events.items()}}
        (self.directory / (name + '.json')).write_text(json.dumps(data, indent=2) + '\n')
        return data, events

    def terminal(self):
        self.injection.raw_key(201, True)
        self.injection.raw_key(201, False)

    def old_input(self, target=None):
        target = target or self.b
        self.injection.key('Super_L', True)
        self.injection.key('Tab')
        self.injection.key('Super_L', False)
        self.injection.key('z')
        x, y = self.exposed_point(target)
        self.injection.motion(x, y)
        self.injection.button()
        self.injection.motion(x - 2, y - 2)

    def exposed_point(self, client):
        windows = self.observer.state()['state']['windows']
        target = next(window for window in windows if window['pid'] == client.process.pid)
        def contains(window, x, y):
            return window['x'] <= x < window['x'] + window['width'] and window['y'] <= y < window['y'] + window['height']
        for x in (target['x'] + target['width'] - 8, target['x'] + 8):
            for y in (target['y'] + target['height'] - 8, target['y'] + 8):
                if not any(window['id'] != target['id'] and window['mapped'] and not window['minimized']
                           and contains(window, x, y) for window in windows):
                    self.event('exposed_point', window=target['id'], x=x, y=y, geometry=target)
                    return x, y
        raise AssertionError('Fixture requires a real exposed point on ' + client.mode)

    def clean_metrics(self):
        def clean():
            metrics = self.observer.request('metrics')
            system = metrics['system_keys']
            modifiers = metrics['keyboard_modifiers']
            if (metrics['keyboard_pressed_count'] or metrics['keyboard_forwarded_pressed_count'] or
                    metrics['pointer_buttons_pressed'] or metrics['pointer_internal_pressed_count'] or metrics['pointer_grabbed'] or
                    any(modifiers[key] for key in ('ctrl', 'alt', 'shift', 'logo', 'caps_lock', 'num_lock')) or
                    any(modifiers['serialized'].values()) or
                    any(system[key] for key in ('physical_keys', 'consumed_keys', 'pending_prefix', 'gesture', 'passthrough'))):
                return None
            return metrics
        return wait(clean, 'released core seat and system-key state')

    def close(self):
        if self.injection:
            self.injection.close()
        for peer in self.connections:
            try:
                peer.close()
            except (ValueError, OSError):
                pass
        for client in reversed(self.clients):
            client.close()
        for child in reversed(self.children):
            stop(child)
        for path, expected in self.paths.items():
            if path.exists():
                info = path.stat()
                if (info.st_dev, info.st_ino, info.st_uid) == expected:
                    path.unlink()
                    self.result.setdefault('removed_stale_owned_paths', []).append(str(path))
        if self.lease:
            self.lease.close()
        shutil.rmtree(self.runtime)
        processes = self.children + [client.process for client in self.clients]
        self.result['process_exits'] = {str(p.pid): p.returncode for p in processes}
        self.result['remaining_pids'] = [p.pid for p in processes if Path(f'/proc/{p.pid}').exists()]
        self.result['cleanup'] = not self.runtime.exists() and not self.result['remaining_pids'] and not any(p.exists() for p in self.paths)


def input_rows(events):
    return {name: [row for row in rows if row['event'] in INPUT_EVENTS] for name, rows in events.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--core', type=Path, default=ROOT / 'target/debug/luma-compositor')
    parser.add_argument('--expected-core-sha256')
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--build-only', action='store_true')
    args = parser.parse_args()
    run = (args.output_dir or ROOT / '.local/verification' /
           f'remote-input-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}').resolve()
    run.mkdir(parents=True, exist_ok=False, mode=0o700)
    binary, build = build_client(run / 'build')
    if args.build_only:
        print(json.dumps(build, indent=2)); return 0
    core = args.core.resolve()
    if args.expected_core_sha256 and digest(core) != args.expected_core_sha256:
        raise RuntimeError('Core ELF differs from requested freeze')
    paths = [Path(__file__), ROOT / 'tests/clients/remote_input_protocol.c', ROOT / 'scripts/control_client.py',
             ROOT / 'scripts/display_lease.py', ROOT / 'Cargo.toml', ROOT / 'Cargo.lock',
             ROOT / 'dependencies/smithay/source.json', *sorted((ROOT / 'dependencies/smithay').glob('*.patch')),
             *sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs'))]
    sources = lambda: {str(path.relative_to(ROOT)): digest(path) for path in paths}
    result = {'scope': __doc__, 'command': ['python3', *os.sys.argv], 'checks': [], 'sessions': [],
              'source_sha256': sources(), 'fixture_build': build, 'core_sha256': digest(core),
              'reference_processes': {str(pid): process_identity(pid) for pid in (4011, 4870)},
              'gpu_validation': False, 'ime_validation': False, 'gateway_validation': False,
              'limitations': ['Native C protocol observers, US X key mapping, private raw compositor only',
                              'No exporter drain, browser transport, real IME or performance claim',
                              'Terminal marker establishes host-stream processing; Wayland sync collects events afterward']}
    shutil.copy2(__file__, run / 'verification-script.py')
    shutil.copy2(ROOT / 'tests/clients/remote_input_protocol.c', run / 'remote_input_protocol.c')
    session = None

    def save():
        (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details)); save(); print(name, flush=True)

    def start(name):
        details = {'name': name}
        result['sessions'].append(details)
        created = Session(run / name, core, binary, details)
        return created

    def deny(peer, command, **values):
        before = session.status()
        reply = session.request(peer, command, **values)
        assert reply['status'] == 'rejected' and isinstance(reply.get('reason'), str), reply
        assert session.status() == before, 'rejected request changed remote lease state'
        return reply

    def register(peer):
        reply = session.request(peer, 'register_remote_owner', source_epoch=session.source)
        assert reply['status'] == 'accepted', reply
        return reply['remote_input']['owner_generation']

    def acquire(peer, generation, previous, lease):
        reply = session.request(peer, 'remote_input_acquire', source_epoch=session.source,
                                owner_generation=generation, previous_terminal=previous, browser_lease=lease)
        assert reply['status'] == 'accepted', reply
        remote = reply['remote_input']
        assert remote['phase'] == 'active' and remote['allows_input'] and remote['expected_terminal'] == previous + 1
        return remote

    def retire(peer, generation, lease):
        return session.request(peer, 'remote_input_begin_retire', source_epoch=session.source,
                               owner_generation=generation, lease_generation=lease['lease_generation'], browser_lease=lease['browser_lease'])

    try:
        session = start('unowned-source'); session.start()
        activation = session.request(session.observer, 'activate', window=session.window(session.a)['id'])
        assert activation['status'] == 'rejected'
        record('explicit activation is rejected while the remote source has no active lease', reply=activation)
        before, events = session.mark('01-before-unowned-input')
        session.old_input()
        session.terminal()
        blocked = session.phase('blocked')
        after, delivered = session.mark('02-unowned-blocked')
        assert input_rows(events) == input_rows(delivered)
        assert before['state']['switcher'] == after['state']['switcher']
        assert [(w['id'], w['active']) for w in before['state']['windows']] == [(w['id'], w['active']) for w in after['state']['windows']]
        assert not any(client.state()['focused'] for client in session.clients)
        assert not blocked['allows_input'] and blocked['blocked_reason'] == 'unexpected_terminal_press'
        assert all(not client.state()['enter_keys'] for client in session.clients)
        record('unowned source drops actual key and pointer input; isolated F23 is consumed and blocks the source', remote_input=blocked)
        wrong = session.connect()
        rejected = deny(wrong, 'register_remote_owner', source_epoch=session.source)
        record('blocked source cannot be reopened by owner registration', reply=rejected)
        session.close(); session = None

        session = start('lease-lifecycle'); session.start()
        owner = session.connect(); foreign = session.connect()
        wrong_source = '0' * 32 if session.source != '0' * 32 else '1' * 32
        bad_source = deny(owner, 'register_remote_owner', source_epoch=wrong_source)
        generation = register(owner)
        assert generation > 0
        bad_peer = deny(foreign, 'remote_input_acquire', source_epoch=session.source,
                        owner_generation=generation, previous_terminal=0, browser_lease='foreign')
        bad_generation = deny(owner, 'remote_input_acquire', source_epoch=session.source,
                              owner_generation=generation + 1, previous_terminal=0, browser_lease='stale')
        bad_previous = deny(owner, 'remote_input_acquire', source_epoch=session.source,
                            owner_generation=generation, previous_terminal=1, browser_lease='early')
        record('wrong source, foreign peer, stale owner and wrong terminal requests are rejected without state mutation',
               replies=[bad_source, bad_peer, bad_generation, bad_previous])
        first = acquire(owner, generation, 0, 'native-first')
        session.activate(session.a)
        before, _ = session.mark('03-first-lease-active')
        window = session.window(session.a)
        session.injection.motion(window['x'] + 90, window['y'] + 90)
        session.injection.button()
        code = session.injection.key('a')
        wait(lambda: session.a.state()['keys'] > before['clients']['app-a']['keys'] and
             session.a.state()['releases'] > before['clients']['app-a']['releases'] and
             session.a.state()['buttons'] > before['clients']['app-a']['buttons'] and
             session.a.state()['button_releases'] > before['clients']['app-a']['button_releases'], 'actual acquired input delivery')
        _, delivered = session.mark('04-first-real-input')
        assert any(row['event'] == 'key' and row['code'] == code and row['state'] == 1 for row in delivered['app-a'])
        assert any(row['event'] == 'key' and row['code'] == code and row['state'] == 0 for row in delivered['app-a'])
        record('acquired lease delivers real native key press/release and pointer input', remote_input=first)

        held_baseline = session.a.state()
        session.injection.key('Shift_L', True)
        session.injection.key('x', True)
        session.injection.button(1, True)
        wait(lambda: session.a.state()['modifiers']['depressed'] and session.a.state()['keys'] == held_baseline['keys'] + 2 and
             session.observer.request('metrics')['pointer_buttons_pressed'] == 1 and
             session.observer.request('metrics')['keyboard_forwarded_pressed_count'] == 2,
             'held native modifiers and pointer button')
        before_held, held_events = session.mark('05-held-before-retire')
        reply = retire(owner, generation, first)
        assert reply['status'] == 'accepted'
        session.phase('draining')
        session.clean_metrics()
        wait(lambda: not session.a.state()['focused'] and not session.a.state()['pointer_focused'],
             'retirement withdraws native keyboard and pointer focus')
        after_retire, retired_events = session.mark('06-retired-releases')
        assert after_retire['clients']['app-a']['leaves'] == before_held['clients']['app-a']['leaves'] + 1
        assert any(row['event'] == 'pointer_leave' for row in retired_events['app-a'][len(held_events['app-a']):])
        record('retirement withdraws native keyboard/pointer focus and clears held seat state', reply=reply)
        session.injection.key('x', False); session.injection.key('Shift_L', False); session.injection.button(1, False)
        session.old_input()
        session.terminal()
        fenced = session.phase('fenced', 1)
        after, delivered = session.mark('07-old-input-fenced')
        assert input_rows(retired_events) == input_rows(delivered)
        assert not after['state']['switcher']['active']
        assert [(w['id'], w['active']) for w in after_retire['state']['windows']] == [(w['id'], w['active']) for w in after['state']['windows']]
        assert not any(client.state()['focused'] for client in session.clients)
        assert not fenced['allows_input']
        session.clean_metrics()
        record('retired old Super Tab, ordinary key, button and motion never reach clients or alter focus', remote_input=fenced)

        second = acquire(owner, generation, 1, 'native-second')
        session.activate(session.b); session.activate(session.a)
        _, entries = session.mark('08-focus-after-retirement')
        for mode in ('app-a', 'app-b'):
            fresh = [row for row in entries[mode] if row['event'] == 'keyboard_enter'][-1]
            assert fresh['keys'] == [], fresh
            assert all(session.clients[['app-a', 'app-b', 'shell'].index(mode)].state()['modifiers'][field] == 0
                       for field in ('depressed', 'latched', 'locked', 'group'))
        record('new lease keyboard.enter carries no retired held keys or stale modifiers')

        old_retire = deny(owner, 'remote_input_begin_retire', source_epoch=session.source, owner_generation=generation,
                          lease_generation=first['lease_generation'], browser_lease=first['browser_lease'])
        wrong_lease = deny(owner, 'remote_input_begin_retire', source_epoch=session.source, owner_generation=generation,
                           lease_generation=second['lease_generation'], browser_lease='wrong-browser')
        before, _ = session.mark('09-new-lease')
        session.injection.key('b')
        wait(lambda: session.a.state()['keys'] == before['clients']['app-a']['keys'] + 1, 'new lease actual key')
        session.injection.key('Super_L', True); session.injection.key('Tab')
        preview = wait(lambda: (state if (state := session.observer.state()['state']['switcher'])['active'] else None),
                       'new lease actual Super Tab preview')
        session.terminal()
        early = session.phase('fenced', 2)
        assert not session.observer.state()['state']['switcher']['active']
        assert not any(client.state()['focused'] for client in session.clients)
        first_retire = retire(owner, generation, second); repeat_retire = retire(owner, generation, second)
        assert first_retire['status'] == repeat_retire['status'] == 'accepted'
        assert first_retire['remote_input'] == repeat_retire['remote_input'] == early
        replay_acquire = session.request(owner, 'remote_input_acquire', source_epoch=session.source,
                                         owner_generation=generation, previous_terminal=1, browser_lease=second['browser_lease'])
        assert replay_acquire['status'] == 'accepted' and replay_acquire['remote_input'] == early
        session.injection.key('Super_L', False)
        record('new lease accepts input; early complete terminal cancels preview and later retire is idempotent',
               remote_input=early, preview_generation=preview['generation'], rejects=[old_retire, wrong_lease])

        third = acquire(owner, generation, 2, 'native-owner-eof')
        session.activate(session.a)
        session.injection.key('Control_L', True)
        session.injection.key('y', True)
        wait(lambda: session.a.state()['modifiers']['depressed'] != 0, 'held modifier before owner EOF')
        session.mark('10-before-owner-eof')
        owner.close(); session.connections.remove(owner)
        draining = session.phase('draining')
        assert draining['owner_peer_id'] is None and draining['owner_pid'] is None
        session.clean_metrics()
        wait(lambda: not session.a.state()['focused'], 'EOF native keyboard leave')
        _, eof_events = session.mark('11-owner-eof-draining')
        early_owner = deny(foreign, 'register_remote_owner', source_epoch=session.source)
        session.injection.key('y', False); session.injection.key('Control_L', False)
        session.old_input(); session.terminal()
        eof_fenced = session.phase('fenced', 3)
        _, eof_after = session.mark('12-owner-eof-fenced')
        assert input_rows(eof_events) == input_rows(eof_after)
        assert not any(client.state()['focused'] for client in session.clients)
        assert not session.observer.state()['state']['switcher']['active']
        record('owner EOF closes input immediately and prevents replacement until old terminal completes',
               remote_input=eof_fenced, early_registration=early_owner, old_lease=third['lease_generation'])

        new_generation = register(foreign)
        assert new_generation > generation
        old_identity = deny(foreign, 'remote_input_acquire', source_epoch=session.source,
                            owner_generation=generation, previous_terminal=3, browser_lease='stale-owner')
        fourth = acquire(foreign, new_generation, 3, 'native-after-owner-replacement')
        session.activate(session.a)
        before, _ = session.mark('13-replacement-active')
        session.injection.motion(*session.exposed_point(session.b)); session.injection.button()
        wait(lambda: session.b.state()['focused'], 'replacement lease pointer activates native B')
        session.injection.key('c')
        wait(lambda: session.b.state()['keys'] == before['clients']['app-b']['keys'] + 1, 'replacement lease native key')
        assert not session.b.state()['enter_keys']
        assert retire(foreign, new_generation, fourth)['status'] == 'accepted'
        session.terminal(); terminal = session.phase('fenced', 4)
        session.clean_metrics()
        assert session.injection.held() == []
        metrics = session.observer.request('metrics')
        assert metrics['remote_input'] == session.status()
        record('new owner and lease restore real pointer/key delivery with monotonic identities and drained final state',
               remote_input=terminal, rejected_old_owner=old_identity, metrics=metrics)
        session.close(); session = None
        result['passed'] = True
    except BaseException:
        result['passed'] = False
        result['error'] = traceback.format_exc(); print(result['error'], flush=True)
    finally:
        if session:
            session.close()
        result['source_sha256_end'] = sources()
        result['sources_unchanged'] = result['source_sha256'] == result['source_sha256_end']
        result['core_unchanged'] = digest(core) == result['core_sha256']
        result['reference_processes_unchanged'] = result['reference_processes'] == {str(pid): process_identity(pid) for pid in (4011, 4870)}
        result['cleanup'] = all(value.get('cleanup', False) for value in result['sessions'])
        result['passed'] &= result['sources_unchanged'] and result['core_unchanged'] and result['reference_processes_unchanged'] and result['cleanup']
        save()
        print(json.dumps({'directory': str(run), 'passed': result['passed'], 'checks': len(result['checks']),
                          'sources_unchanged': result['sources_unchanged'], 'cleanup': result['cleanup']}, indent=2))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
