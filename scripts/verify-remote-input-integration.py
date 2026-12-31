#!/usr/bin/env python3
"""Real launcher/gateway/exporter lease boundaries on one private native session.

A fully authenticated RFB 3.8 client supplies input. Kernel socket queues prove
old bytes are downstream before retirement; core terminal acknowledgements, real
application text and replacement leases prove ordering. This is not Chromium,
IME, physical latency, GPU, or unrestricted X11 writer verification.
"""
import argparse
import base64
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid

from capture import capture
from control_client import ControlClient
from display_lease import DisplayLease, wait_xserver
from qt_runtime import PREFIX_ENV as QT_PREFIX_ENV, prepare as prepare_qt
from remote_exporter import default_exporter_build
from validation import PRIVATE_BROWSER_IME_COMMAND, unix_socket_inode

ROOT = Path(__file__).resolve().parents[1]
SESSION_IME_COMMANDS = {
    (b'fcitx5', b'-D', b'--disable=xcb,xim,notificationitem,notifications', b'--ui=classicui'),
    (b'fcitx5', b'-D', b'--disable=notificationitem,notifications', b'--ui=classicui', b'--enable=xcb,xim'),
}


def digest(path):
    with Path(path).open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


def identity(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
        return {'pid': int(pid), 'start_ticks': fields[19], 'state': fields[0]}
    except (FileNotFoundError,ProcessLookupError):
        return None


def verification_directories():
    directories = {(ROOT/'.local/verification').resolve()}
    try:
        worktrees = subprocess.check_output(
            ['git', '-C', str(ROOT), 'worktree', 'list', '--porcelain', '-z'],
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return directories
    for field in worktrees.split(b'\0'):
        if field.startswith(b'worktree '):
            directory = Path(os.fsdecode(field[len(b'worktree '):]))/'.local/verification'
            if directory.is_dir():
                directories.add(directory.resolve())
    return directories


def namespace_pids(process):
    # NStgid lists process IDs from the procfs mount's namespace down to
    # the process's own namespace. Never mix IDs from different levels.
    for line in (process/'status').read_bytes().splitlines():
        if line.startswith(b'NStgid:'):
            ids = tuple(map(int, line.split()[1:]))
            if ids and ids[0] == int(process.name) and min(ids) > 0:
                return ids
    return ()


def verification_input_method(pid, directories, *, proc=Path('/proc')):
    # The document verifier cannot read sibling process environments from its
    # private user namespace. Use the live launcher and the child's identity.
    try:
        process = proc / str(pid)
        parent_pid = int((process/'stat').read_text().rsplit(') ', 1)[1].split()[1])
        parent = proc / str(parent_pid)
        args = (parent/'cmdline').read_bytes().rstrip(b'\0').split(b'\0')
        arguments = iter(args[1:])
        for argument in arguments:
            if argument[:2] in (b'-c', b'-m'):
                return False
            if argument == b'--':
                argument = next(arguments)
                break
            if argument in (b'-W', b'-X'):
                next(arguments)
            elif not argument.startswith(b'-'):
                break
        else:
            return False
        launcher = Path(os.fsdecode(argument))
        if launcher.name == 'verify-browser-local-ime.py':
            command = (process/'cmdline').read_bytes().rstrip(b'\0').split(b'\0')
            return tuple(map(os.fsdecode, command)) == PRIVATE_BROWSER_IME_COMMAND
        if launcher.parts[-2:] == ('scripts', 'session_entry.py'):
            if next(arguments) != b'scripts/run-session.py':
                return False
        elif launcher.parts[-2:] != ('scripts', 'run-session.py'):
            return False
        output = b''
        for arg in arguments:
            option, separator, value = arg.partition(b'=')
            if option == b'--output-dir':
                output = value if separator else next(arguments)
        run = Path(os.fsdecode(output))
        if not run.is_absolute():
            return False
        run = run.resolve()
        if not any(run.is_relative_to(directory) for directory in directories):
            return False
        manifest = run/'session.json'
        if not manifest.is_file():
            # Fcitx starts before the supervisor publishes the session manifest.
            if b'--with-ime' not in args:
                return False
            command = tuple((process/'cmdline').read_bytes().rstrip(b'\0').split(b'\0'))
            if command in SESSION_IME_COMMANDS:
                return True
            # Another worktree may use different Fcitx options. Only exempt
            # those processes once the launcher's manifest confirms both IDs.
            wait(lambda: manifest.is_file() or not process.exists(), 'session manifest', timeout=2)
        session = json.loads(manifest.read_bytes())
        if not isinstance(session, dict):
            return False
        recorded = session.get('session_pid'), session.get('ime_pid')
        if not all(type(value) is int and value > 0 for value in recorded):
            return False
        if recorded == (parent_pid, pid):
            return True
        # A parallel verifier may run the supervisor and Fcitx together in
        # a private PID namespace. Its manifest records their local IDs.
        supervisors, inputs = namespace_pids(parent), namespace_pids(process)
        return (len(supervisors) == len(inputs) > 1
                and recorded == (supervisors[-1], inputs[-1]))
    except (IndexError, OSError, RuntimeError, StopIteration, ValueError):
        return False


def reference_processes():
    # Observe existing desktop services, not obsolete numeric PID assumptions.
    result = {}
    directories = verification_directories()
    rows = subprocess.check_output(['ps', '-u', str(os.getuid()), '-o', 'pid=,comm='], text=True)
    for row in rows.splitlines():
        pid, command = row.strip().split(None, 1)
        if command in ('Xtigervnc', 'xfce4-session', 'fcitx5', 'websockify'):
            if command == 'fcitx5' and verification_input_method(int(pid), directories):
                continue
            current = identity(int(pid))
            if current is not None:
                result[pid] = dict(current, command=command)
    return result


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return {}


def wait(predicate, label, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.01)
    raise TimeoutError(label)


def source_hashes():
    paths = set()
    for directory, patterns in [('remote', ('*.py', '*.js', '*.html', '*.css')),
                                ('shell', ('*.py', '*.qml')),
                                ('crates/luma-compositor/src', ('*.rs',)),
                                ('protocols', ('*.xml',)),
                                ('dependencies/smithay', ('*.json', '*.patch')),
                                ('dependencies/qt-wayland', ('*.txt', '*.conf', '*.patch')),
                                ('dependencies/remote-exporter', ('*.py', '*.c', '*.patch'))]:
        for pattern in patterns:
            paths.update(path for path in (ROOT / directory).rglob(pattern) if path.is_file())
    paths.update(ROOT / name for name in ('Cargo.toml', 'Cargo.lock', 'tests/clients/gtk_probe.py',
        'dependencies/remote-exporter/source.json', 'scripts/verify-remote-input-integration.py',
        'scripts/run-session.py', 'scripts/run-session.sh', 'scripts/env.sh', 'scripts/application_model.py',
        'scripts/application_service.py', 'scripts/application_process.py', 'scripts/desktop_catalog.py',
        'scripts/validation.py', 'scripts/validation_dock.py', 'scripts/validation_remote.py',
        'scripts/control_client.py', 'scripts/capture.py', 'scripts/display_lease.py', 'scripts/qt_runtime.py',
        'scripts/remote_exporter.py'))
    return {str(path.relative_to(ROOT)): digest(path) for path in sorted(paths)}


def remote_regular_files():
    # Include caches and unknown names: a dependency recording hook once wrote
    # unexpected files here even though transport behavior itself passed.
    directory = ROOT / 'remote'
    return sorted(str(path.relative_to(directory)) for path in directory.rglob('*')
                  if stat.S_ISREG(path.lstat().st_mode))


class RfbWebSocket:
    """Standard masked WebSocket + RFB 3.8; no synthetic application hooks."""
    def __init__(self, base, cookie, lease, log):
        self.log = log
        self.socket = socket.create_connection(('127.0.0.1', int(base.rsplit(':', 1)[1])), timeout=5)
        self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.lock = threading.Lock()
        self.condition = threading.Condition()
        self.data = bytearray()
        self.wire = bytearray()
        self.error = None
        self.stopping = False
        key = base64.b64encode(os.urandom(16)).decode()
        headers = [f'GET /websocket?lease={lease} HTTP/1.1', 'Host: ' + base.split('://')[1],
                   'Origin: ' + base, 'Upgrade: websocket', 'Connection: Upgrade',
                   'Sec-WebSocket-Version: 13', 'Sec-WebSocket-Key: ' + key, 'Cookie: ' + cookie]
        self.socket.sendall(('\r\n'.join(headers) + '\r\n\r\n').encode())
        response = bytearray()
        while b'\r\n\r\n' not in response:
            response.extend(self.socket.recv(4096))
            assert len(response) < 16384
        header, initial = bytes(response).split(b'\r\n\r\n', 1)
        assert header.startswith(b'HTTP/1.1 101'), header
        fields = dict(line.split(b':', 1) for line in header.split(b'\r\n')[1:])
        expected = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest())
        assert next(v.strip() for k, v in fields.items() if k.lower() == b'sec-websocket-accept') == expected
        self.wire.extend(initial)
        self.socket.settimeout(1)
        self.thread = threading.Thread(target=self.read_loop, daemon=True)
        self.thread.start()

    def exact(self, size):
        while len(self.wire) < size:
            try:
                chunk = self.socket.recv(65536)
            except socket.timeout:
                if self.stopping:
                    raise EOFError('local shutdown')
                continue
            if not chunk:
                raise EOFError('gateway closed WebSocket')
            self.wire.extend(chunk)
        data = bytes(self.wire[:size]); del self.wire[:size]
        return data

    def frame(self, opcode, payload):
        mask = os.urandom(4)
        length = len(payload)
        assert length < 65536
        prefix = bytes([0x80 | opcode, 0x80 | length]) if length < 126 else bytes([0x80 | opcode, 0xfe]) + struct.pack('!H', length)
        encoded = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        with self.lock:
            self.socket.sendall(prefix + mask + encoded)

    def read_loop(self):
        try:
            fragment = bytearray()
            while not self.stopping:
                first, second = self.exact(2)
                assert not second & 0x80, 'server frames must be unmasked'
                length = second & 127
                if length == 126:
                    length = struct.unpack('!H', self.exact(2))[0]
                elif length == 127:
                    length = struct.unpack('!Q', self.exact(8))[0]
                assert length <= 2 * 1024 * 1024
                payload = self.exact(length)
                opcode = first & 15
                if opcode == 9:
                    self.frame(10, payload)
                elif opcode == 8:
                    raise EOFError('gateway close frame')
                elif opcode in (0, 2):
                    fragment.extend(payload)
                    if first & 0x80:
                        with self.condition:
                            self.data.extend(fragment)
                            fragment.clear()
                            self.condition.notify_all()
                else:
                    assert opcode == 10, opcode
        except BaseException as error:
            with self.condition:
                self.error = repr(error)
                self.condition.notify_all()

    def receive(self, size):
        deadline = time.monotonic() + 8
        with self.condition:
            while len(self.data) < size:
                if self.error:
                    raise RuntimeError(self.error)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f'RFB receive {len(self.data)}/{size}')
                self.condition.wait(remaining)
            output = bytes(self.data[:size]); del self.data[:size]
            return output

    def send(self, payload, label):
        self.log('rfb_sent', label=label, bytes=len(payload), hex=payload.hex())
        self.frame(2, payload)

    def handshake(self):
        banner = self.receive(12)
        assert banner == b'RFB 003.008\n', banner
        self.send(banner, 'RFB version')
        kinds = self.receive(self.receive(1)[0])
        assert 1 in kinds
        self.send(b'\x01', 'None security inside authenticated gateway')
        assert self.receive(4) == b'\0' * 4
        self.send(b'\x01', 'shared ClientInit')
        initial = self.receive(24)
        name_length = struct.unpack('!I', initial[20:24])[0]
        assert name_length < 4096
        name = self.receive(name_length).decode(errors='replace')
        return {'version': banner.decode().strip(), 'width': int.from_bytes(initial[:2], 'big'),
                'height': int.from_bytes(initial[2:4], 'big'), 'bits_per_pixel': initial[4], 'framebuffer_name': name}

    def close(self):
        self.stopping = True
        try:
            self.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.socket.close()
        self.thread.join(timeout=2)


def key(symbol, down):
    return struct.pack('!BBHI', 4, int(down), 0, symbol)


def pointer(mask, x, y):
    return struct.pack('!BBHH', 5, mask, int(x), int(y))


class HostState:
    """Read-only X queries; all test input comes through the actual exporter."""
    def __init__(self, display, authority):
        self.xlib = ctypes.CDLL('libX11.so.6')
        ptr = ctypes.c_void_p
        self.xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.xlib.XOpenDisplay.restype = ptr
        self.xlib.XCloseDisplay.argtypes = [ptr]
        self.xlib.XDefaultRootWindow.argtypes = [ptr]
        self.xlib.XDefaultRootWindow.restype = ctypes.c_ulong
        self.xlib.XQueryKeymap.argtypes = [ptr, ptr]
        self.xlib.XQueryPointer.argtypes = [ptr, ctypes.c_ulong, ptr, ptr, ptr, ptr, ptr, ptr, ptr]
        previous = os.environ.get('XAUTHORITY')
        os.environ['XAUTHORITY'] = authority
        try:
            self.display = self.xlib.XOpenDisplay(display.encode())
        finally:
            if previous is None:
                os.environ.pop('XAUTHORITY', None)
            else:
                os.environ['XAUTHORITY'] = previous
        assert self.display, 'private X server query connection'

    def read(self):
        keys = (ctypes.c_ubyte * 32)()
        self.xlib.XQueryKeymap(self.display, keys)
        root, child = ctypes.c_ulong(), ctypes.c_ulong()
        rx, ry, wx, wy = [ctypes.c_int() for _ in range(4)]
        mask = ctypes.c_uint()
        assert self.xlib.XQueryPointer(self.display, self.xlib.XDefaultRootWindow(self.display),
                                      ctypes.byref(root), ctypes.byref(child), ctypes.byref(rx), ctypes.byref(ry),
                                      ctypes.byref(wx), ctypes.byref(wy), ctypes.byref(mask))
        return {'keys': [code for code in range(8, 256) if keys[code // 8] & (1 << (code % 8))],
                'buttons': mask.value & 0x1f00, 'mask': mask.value, 'position': [rx.value, ry.value]}

    def close(self):
        if self.display:
            self.xlib.XCloseDisplay(self.display)
            self.display = None


def mapped_libraries(pid, pattern):
    paths = {line.split(maxsplit=5)[-1] for line in Path(f'/proc/{pid}/maps').read_text().splitlines()
             if re.search(pattern, line)}
    assert paths and not any(path.endswith(' (deleted)') for path in paths), paths
    return {path: digest(path) for path in sorted(paths)}


def supervisor_parent(config_path):
    """Internal fixture: this process really parents core and owns its peer."""
    config = read_json(config_path)
    core = supervisor = None
    try:
        with Path(config['core_log']).open('wb') as log:
            core = subprocess.Popen([config['compositor']], env=config['environment'],
                                    cwd=ROOT, stdout=log, stderr=log, start_new_session=True)
        def ready():
            if core.poll() is not None:
                raise RuntimeError('raw core exited before ready')
            return (Path(config['environment']['XDG_RUNTIME_DIR']) / 'control.sock').exists() and 'LUMA_READY' in Path(config['core_log']).read_text()
        wait(ready, 'raw supervised core ready', 30)
        print(json.dumps({'event': 'ready', 'parent_pid': os.getpid(), 'core_pid': core.pid,
                          'core_sha256': digest(f'/proc/{core.pid}/exe')}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)['command']
            if command == 'register':
                if supervisor is None:
                    supervisor = ControlClient(config['environment']['XDG_RUNTIME_DIR'])
                value = supervisor.request('register_remote_supervisor', source_epoch=config['source'])
            elif command == 'other-peer':
                with ControlClient(config['environment']['XDG_RUNTIME_DIR']) as other:
                    value = {'register': other.request('register_remote_supervisor', source_epoch=config['source']),
                             'fail': other.request('remote_input_source_failed', source_epoch=config['source'], reason='exporter_exited')}
            elif command == 'close-supervisor':
                supervisor.close(); supervisor = None
                value = {'parent_alive': True, 'core_alive': core.poll() is None}
            elif command == 'status':
                value = {'parent_alive': True, 'core_alive': core.poll() is None, 'supervisor_open': supervisor is not None}
            elif command == 'shutdown':
                print(json.dumps({'event': 'reply', 'command': command, 'value': {'stopping': True}}), flush=True)
                break
            else:
                raise ValueError(command)
            print(json.dumps({'event': 'reply', 'command': command, 'value': value}), flush=True)
        return 0
    except BaseException:
        traceback.print_exc()
        return 1
    finally:
        if supervisor:
            supervisor.close()
        if core and core.poll() is None:
            core.terminate()
            try:
                core.wait(timeout=5)
            except subprocess.TimeoutExpired:
                core.kill(); core.wait(timeout=3)


def verify_supervisor(directory, compositor, expected_sha):
    directory.mkdir(mode=0o700)
    runtime = Path(tempfile.mkdtemp(prefix='luma-remote-supervisor-'))
    source = secrets.token_hex(16)
    result = {'scope': 'real compositor parent identity and supervisor control EOF', 'checks': [], 'source_epoch': source}
    lease = xvfb = parent = owner = None
    pidfds, paths = {}, []
    current = 'raw supervisor startup'

    def track(pid):
        pidfds[pid] = os.pidfd_open(pid)
        result.setdefault('owned_processes', []).append(identity(pid))

    def read_reply():
        assert select.select([parent.stdout], [], [], 35)[0], 'parent fixture reply timeout'
        line = parent.stdout.readline()
        assert line, 'parent fixture stdout EOF'
        with (directory / 'parent-replies.jsonl').open('a') as log:
            log.write(line)
        return json.loads(line)

    def command(name):
        parent.stdin.write(json.dumps({'command': name}) + '\n'); parent.stdin.flush()
        reply = read_reply()
        assert reply['event'] == 'reply' and reply['command'] == name
        return reply['value']

    def record(name, **values):
        result['checks'].append(dict(name=name, passed=True, **values))

    try:
        environment = dict(os.environ)
        for name in list(environment):
            if name.startswith(('DBUS_', 'AT_SPI_', 'LUMA_')) or name in ('DISPLAY', 'XAUTHORITY', 'WAYLAND_DISPLAY', 'SESSION_MANAGER'):
                environment.pop(name, None)
        lease = DisplayLease(100, 200)
        token = secrets.token_urlsafe(32)
        (runtime / 'control.token').write_text(token); (runtime / 'control.token').chmod(0o600)
        environment.update(DISPLAY=f':{lease.number}', XAUTHORITY=str(directory / 'Xauthority'), XDG_RUNTIME_DIR=str(runtime),
                           LUMA_CONTROL_TOKEN=token, LUMA_REMOTE_INPUT_SOURCE=source, LUMA_REMOTE_INPUT_SUPERVISED='1',
                           LIBGL_ALWAYS_SOFTWARE='1', WINIT_UNIX_BACKEND='x11', WAYLAND_DEBUG='server')
        subprocess.run(['xauth', '-f', environment['XAUTHORITY'], 'add', environment['DISPLAY'], '.', secrets.token_hex(16)],
                       check=True, capture_output=True)
        with (directory / 'xvfb.log').open('wb') as log:
            xvfb = subprocess.Popen(['Xvfb', environment['DISPLAY'], '-screen', '0', '1280x800x24', '-nolisten', 'tcp',
                                     '-auth', environment['XAUTHORITY'], '-noreset'], env=environment,
                                    stdout=log, stderr=log, start_new_session=True, pass_fds=(lease.fd,))
        track(xvfb.pid); wait_xserver(xvfb, lease.number)
        paths = [Path('/tmp/.X11-unix/X' + str(lease.number)), Path('/tmp/.X' + str(lease.number) + '-lock')]
        config = directory / 'parent-config.json'
        config.write_text(json.dumps({'source': source, 'environment': environment, 'compositor': str(compositor),
                                      'core_log': str(directory / 'compositor.log')}))
        config.chmod(0o600)
        with (directory / 'parent-stderr.log').open('wb') as log:
            parent = subprocess.Popen([sys.executable, str(Path(__file__)), '--supervisor-parent', str(config)],
                                      cwd=ROOT, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=log, text=True, bufsize=1, start_new_session=True)
        track(parent.pid)
        ready = read_reply()
        assert ready['event'] == 'ready' and ready['parent_pid'] == parent.pid and ready['core_sha256'] == expected_sha
        track(ready['core_pid'])
        actual_parent = int(Path(f'/proc/{ready["core_pid"]}/stat').read_text().rsplit(') ', 1)[1].split()[1])
        assert actual_parent == parent.pid
        result['runtime'] = {'display': environment['DISPLAY'], 'core_pid': ready['core_pid'], 'actual_parent_pid': actual_parent,
                             'running_core_sha256': ready['core_sha256']}
        owner = ControlClient(runtime)
        initial = owner.request('remote_input_status')['remote_input']
        foreign = owner.request('register_remote_supervisor', source_epoch=source)
        foreign_fail = owner.request('remote_input_source_failed', source_epoch=source, reason='exporter_exited')
        assert foreign['status'] == 'rejected' and foreign['reason'] == 'remote_supervisor_pid_mismatch'
        assert foreign_fail['status'] == 'rejected' and foreign_fail['reason'] == 'remote_supervisor_mismatch'
        registered_owner = owner.request('register_remote_owner', source_epoch=source)
        assert registered_owner['status'] == 'accepted'
        values = dict(source_epoch=source, owner_generation=registered_owner['remote_input']['owner_generation'],
                      previous_terminal=0, browser_lease='supervisor-actual-parent')
        missing = owner.request('remote_input_acquire', **values)
        assert missing['status'] == 'rejected' and missing['reason'] == 'remote_supervisor_not_registered'
        registered = command('register')
        assert registered['status'] == 'accepted'
        acquired = owner.request('remote_input_acquire', **values)
        assert acquired['status'] == 'accepted' and acquired['remote_input']['phase'] == 'active'
        record('only the actual parent can register supervision and grant is refused before registration',
               initial=initial, nonparent_register=foreign, nonparent_fail=foreign_fail, missing=missing,
               supervisor=registered, acquired=acquired)

        current = 'same parent different peer'
        other = command('other-peer')
        assert other['register']['status'] == 'rejected' and other['register']['reason'] == 'remote_supervisor_in_use'
        assert other['fail']['status'] == 'rejected' and other['fail']['reason'] == 'remote_supervisor_mismatch'
        assert owner.request('remote_input_status')['remote_input']['phase'] == 'active'
        record('a second peer from the same actual parent cannot replace or fail the registered supervisor', rejected=other)

        current = 'supervisor control EOF while parent stays alive'
        closed = command('close-supervisor')
        assert closed == {'parent_alive': True, 'core_alive': True}
        def blocked():
            value = owner.request('remote_input_status')['remote_input']
            return value if value['phase'] == 'blocked' else None
        failed = wait(blocked, 'supervisor EOF permanently blocks core')
        assert failed['blocked_reason'] == 'remote_supervisor_closed'
        parent_status = command('status')
        assert parent_status == {'parent_alive': True, 'core_alive': True, 'supervisor_open': False}
        assert identity(parent.pid) and identity(ready['core_pid'])
        retry = command('register')
        retry_acquire = owner.request('remote_input_acquire', **values)
        assert retry['status'] == 'rejected' and retry_acquire['status'] == 'rejected'
        assert owner.request('remote_input_status')['remote_input']['phase'] == 'blocked'
        record('closing only supervisor control permanently blocks input while the real parent and core remain alive',
               blocked=failed, parent_status=parent_status, retry_register=retry, retry_acquire=retry_acquire)
        result['passed'] = True
    except BaseException:
        result.update(passed=False, failed_stage=current, error=traceback.format_exc())
    finally:
        if owner:
            owner.close()
        if parent and parent.poll() is None:
            try:
                command('shutdown'); parent.wait(timeout=10)
            except (BrokenPipeError, AssertionError, OSError, subprocess.TimeoutExpired):
                parent.terminate()
                try:
                    parent.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    parent.kill(); parent.wait(timeout=3)
                result['parent_forced'] = True
        if xvfb and xvfb.poll() is None:
            xvfb.terminate()
            try:
                xvfb.wait(timeout=3)
            except subprocess.TimeoutExpired:
                xvfb.kill(); xvfb.wait(timeout=3)
                result['xvfb_forced'] = True
        remaining = []
        for pid, fd in pidfds.items():
            if not select.select([fd], [], [], 0)[0]:
                remaining.append(pid)
                signal.pidfd_send_signal(fd, signal.SIGKILL); select.select([fd], [], [], 2)
            os.close(fd)
        shutil.rmtree(runtime)
        if lease:
            lease.close()
        result['cleanup'] = {'parent_exit': parent.returncode if parent else None, 'xvfb_exit': xvfb.returncode if xvfb else None,
                             'unexpected_remaining_before_fallback': remaining, 'runtime_removed': not runtime.exists(),
                             'display_paths_removed': all(not path.exists() for path in paths)}
        result['passed'] = bool(result.get('passed') and not remaining and not result.get('parent_forced') and
                                not result.get('xvfb_forced') and result['cleanup']['parent_exit'] == 0 and
                                result['cleanup']['xvfb_exit'] == 0 and result['cleanup']['runtime_removed'] and
                                result['cleanup']['display_paths_removed'])
        (directory / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--expected-compositor-sha256', required=True)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--remote-exporter-build', type=Path, default=default_exporter_build())
    args = parser.parse_args()
    compositor = ROOT / 'target' / args.profile / 'luma-compositor'
    case = (args.output_dir or ROOT / '.local/verification' /
            f'remote-input-integration-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}').resolve()
    case.mkdir(parents=True, exist_ok=False, mode=0o700)
    run = case / 'session'
    (case / 'verification-script.py').write_bytes(Path(__file__).read_bytes())
    build_dir = args.remote_exporter_build.resolve()
    build = read_json(build_dir / 'build.json')
    result = {'scope': __doc__, 'command': [sys.executable, *sys.argv], 'checks': [], 'stages': [],
              'source_sha256': source_hashes(), 'reference_processes': reference_processes(),
              'remote_regular_files_before': remote_regular_files(),
              'limitations': ['Raw authenticated RFB client, not browser lifecycle or real Fcitx',
                              'One isolated fixed keyboard layout; no other X11 input writer',
                              'Terminal observation proves sequence order, not a same-dispatch or latency bound'],
              'gpu_validation': False, 'browser_validation': False, 'ime_validation': False}
    process = session = control = host = ws = None
    stopped_exporter = False
    exporter = gateway = None
    owned, pidfds, display_paths, sockets = {}, {}, {}, []
    immutable_files = {}
    base, cookie, browser_lease = '', '', None
    current_stage = 'session startup'

    def save():
        (case / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')

    def event(name, **values):
        with (case / 'operations.jsonl').open('a') as log:
            log.write(json.dumps(dict(event=name, monotonic_ns=time.monotonic_ns(), **values), ensure_ascii=False) + '\n')

    def record(name, **values):
        result['checks'].append(dict(name=name, passed=True, **values))
        save(); print(name, flush=True)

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

    def send_signal(pid, value):
        assert pid in owned and pid not in (4011, 4870)
        event('owned_signal', pid=pid, signal=int(value), identity=identity(pid))
        signal.pidfd_send_signal(pidfds[pid], value)

    def request(command, **values):
        reply = control.request(command, **values)
        event('control', command=command, values=values, reply=reply)
        return reply

    def http(path, data=None):
        headers = {'Origin': base}
        if cookie:
            headers['Cookie'] = cookie
        if data is not None:
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(base + path, headers=headers,
                                         data=json.dumps(data).encode() if data is not None else None)
        try:
            response = urllib.request.urlopen(request, timeout=4)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            content = response.read()
            body = json.loads(content) if content else None
            return response.status, dict(response.headers), body

    def websocket_status():
        attempt = str(uuid.uuid4())
        with socket.create_connection(('127.0.0.1', int(base.rsplit(':', 1)[1])), timeout=3) as connection:
            lines = [f'GET /websocket?lease={attempt} HTTP/1.1', 'Host: ' + base.split('://')[1],
                     'Origin: ' + base, 'Cookie: ' + cookie, 'Upgrade: websocket', 'Connection: Upgrade',
                     'Sec-WebSocket-Version: 13', 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==']
            connection.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode())
            response = connection.recv(4096)
            status = int(response.split(b' ', 2)[1])
            event('websocket_rejected', attempt=attempt, status=status)
            return status

    def authenticate(metadata):
        nonlocal base, cookie, gateway
        base, cookie, gateway = metadata['url'].rstrip('/'), '', metadata['pid']
        gather(process.pid)
        secret = (run / 'remote-url').read_text().strip().split('#token=', 1)[1]
        code, headers, body = http('/session', {'token': secret})
        assert code == 200 and body['authenticated']
        cookie = headers['Set-Cookie'].split(';', 1)[0]
        assert 'HttpOnly' in headers['Set-Cookie'] and 'SameSite=Strict' in headers['Set-Cookie']
        event('gateway_authenticated', gateway=identity(gateway), url=base)

    try:
        assert build.get('passed'), 'exporter build did not pass'
        immutable_files[str(build_dir / 'build.json')] = digest(build_dir / 'build.json')
        immutable_files[str(build_dir / build['binary']['path'])] = build['binary']['sha256']
        immutable_files.update({str(build_dir / path): expected for path, expected in build['built_sources'].items()})
        original_root = Path(build['output'])
        for name, expected in build['linked_libraries'].items():
            path = Path(name)
            if path.is_relative_to(original_root):
                path = (build_dir/path.relative_to(original_root)).resolve(strict=True)
                if not path.is_relative_to(build_dir):
                    raise ValueError('Exporter library escapes the selected build')
            immutable_files[str(path)] = expected
        immutable_files[str(compositor)] = args.expected_compositor_sha256
        qt_environment, qt_build = prepare_qt(os.environ, 'luma')
        immutable_files[qt_build['receipt_library']] = qt_build['library_sha256']
        assert all(digest(path) == expected for path, expected in immutable_files.items())
        result['artifact_sha256'] = immutable_files.copy()
        result['supervisor_validation'] = verify_supervisor(case / 'supervisor', compositor, args.expected_compositor_sha256)
        assert result['supervisor_validation']['passed'], result['supervisor_validation'].get('error', 'supervisor cleanup failed')
        for check in result['supervisor_validation']['checks']:
            record(check['name'], **{key: value for key, value in check.items() if key not in ('name', 'passed')})
        environment = dict(os.environ)
        for name in list(environment):
            if name.startswith(('DBUS_', 'AT_SPI_', 'LUMA_')) or name in ('DISPLAY', 'XAUTHORITY', 'WAYLAND_DISPLAY', 'SESSION_MANAGER'):
                environment.pop(name, None)
        if QT_PREFIX_ENV in qt_environment:
            environment[QT_PREFIX_ENV] = qt_environment[QT_PREFIX_ENV]
        environment['WAYLAND_DEBUG'] = 'server'
        command = [str(ROOT / 'scripts/run-session.sh'), '--profile', args.profile, '--with-demo', '--with-gtk', '--with-remote',
                   '--remote-exporter-build', str(build_dir), '--output-dir', str(run)]
        result['session_command'] = command
        with (case / 'supervisor.log').open('wb') as log:
            process = subprocess.Popen(command, env=environment, cwd=ROOT, stdout=log, stderr=log, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError('session exited before manifest; see supervisor.log')
            return (run / 'session.json').exists()
        wait(ready, 'private supervised remote session', 45)
        session = read_json(run / 'session.json')
        gather(process.pid)
        assert session['display'] != ':1'
        exporter = session['remote_exporter']['pid']
        assert exporter not in (4011, 4870)
        result['session'] = session
        result['running_core_sha256'] = digest(f'/proc/{session["compositor_pid"]}/exe')
        assert result['running_core_sha256'] == args.expected_compositor_sha256
        assert result['running_core_sha256'] == session['compositor_build']['sha256']
        assert session['qt_build'] == qt_build
        result['exporter'] = {'identity': identity(exporter), 'binary_sha256': digest(f'/proc/{exporter}/exe'),
                              'command': owned[exporter]['command'],
                              'mapped_libraries': mapped_libraries(exporter, r'/libvnc(?:server|client)\.so')}
        assert result['exporter']['binary_sha256'] == build['binary']['sha256']
        assert all(value in build['linked_libraries'].values() for value in result['exporter']['mapped_libraries'].values())
        assert result['exporter']['identity']['start_ticks'] == str(session['remote_exporter']['start_ticks'])
        result['qt_mappings'] = {str(session[name]): mapped_libraries(session[name], r'/libQt6WaylandClient\.so')
                                 for name in ('shell_pid', 'demo_pid')}
        assert all(value == session['qt_build']['library_sha256'] for paths in result['qt_mappings'].values() for value in paths.values())
        number = session['display'][1:]
        for path in (Path('/tmp/.X11-unix/X' + number), Path('/tmp/.X' + number + '-lock')):
            info = path.stat(); display_paths[path] = (info.st_dev, info.st_ino, info.st_uid)
        control, host = ControlClient(session['runtime']), HostState(session['display'], session['xauthority'])
        state = lambda: control.state()['state']
        metrics = lambda: control.request('metrics')
        remote = lambda: control.request('remote_input_status')['remote_input']
        clients = lambda: {'qt': read_json(run / 'qt-ime.json'), 'gtk': read_json(run / 'gtk-state.json')}
        source = session['remote_input_source']
        assert re.fullmatch(r'[0-9a-fA-F]{32}', source)

        def window(kind):
            pid = session['demo_pid' if kind == 'qt' else 'gtk_pid']
            return next((window for window in state()['windows'] if window['pid'] == pid and window['mapped'] and window['buffer']), None)

        def snapshot(name):
            value = {'name': name, 'time_ns': time.monotonic_ns(), 'state': state(), 'metrics': metrics(),
                     'clients': clients(), 'host_input': host.read(), 'exporter': identity(exporter)}
            result['stages'].append(value); save(); return value

        def clean(*, closed=False, physical=False):
            def check():
                value = metrics(); current = state(); gate, system, mods = value['ime_gate'], value['system_keys'], value['keyboard_modifiers']
                zero = ('keyboard_pressed_count', 'keyboard_forwarded_pressed_count', 'pointer_buttons_pressed', 'pointer_internal_pressed_count')
                if (any(value[name] for name in zero) or value['pointer_grabbed'] or gate['pending_keys'] or gate['suppressed_keys'] or
                    any(system[name] for name in ('physical_keys', 'consumed_keys', 'pending_prefix', 'gesture', 'passthrough')) or
                    any(mods[name] for name in ('ctrl', 'alt', 'shift', 'logo', 'caps_lock', 'num_lock')) or any(mods['serialized'].values())):
                    return None
                if closed and (any(window['active'] for window in current['windows']) or current['switcher']['active'] or clients()['qt'].get('focused')):
                    return None
                physical_input = host.read()
                if physical and (physical_input['keys'] or physical_input['buttons']):
                    return None
                return {'metrics': value, 'state': current, 'host_input': physical_input}
            return wait(check, 'neutral seat' + (' and host' if physical else '') + (' with focus withdrawn' if closed else ''))

        def phase(name, count=None, owner=None):
            def check():
                value = remote()
                return value if (value['phase'] == name and (count is None or value['terminal_count'] == count) and
                                 (owner is None or (value['owner_peer_id'] is not None) == owner)) else None
            return wait(check, f'core {name}, terminal={count}, owner={owner}')

        def gateway_state():
            code, _, body = http('/session')
            assert code == 200
            return body

        def connect(label):
            nonlocal ws, browser_lease
            wait(lambda: gateway_state().get('input_ready'), 'gateway ready after actual terminal')
            browser_lease = str(uuid.uuid4())
            ws = RfbWebSocket(base, cookie, browser_lease, event)
            sockets.append(ws)
            handshake = ws.handshake()
            active = phase('active')
            assert active['browser_lease'] == browser_lease and active['source_epoch'] == source
            event('authenticated_rfb_ready', label=label, handshake=handshake, remote_input=active)
            return active

        # Import after this module's transport classes exist: validation_remote
        # loads those classes too. All preparation uses this actual owner socket.
        from validation_remote import RemoteInput
        from validation_dock import activate_window_menu
        class ActualOwnerEvents(RemoteInput):
            def __init__(self):
                self.position = (0, 0)
                self.buttons = 0
            def send(self, payload, label):
                ws.send(payload, label)
        actual_events = ActualOwnerEvents()

        def click(kind):
            target = window(kind)
            activate_window_menu(control, run, target['id'], actual_events.input)
            wait(lambda: window(kind)['active'], kind + ' actual Dock activation')
            target = window(kind)
            if kind == 'gtk':
                box = read_json(run / 'gtk-geometry.json')['entry']
                x = target['x'] - target['geometry_offset']['x'] + box[0] + box[2] // 2
                y = target['y'] - target['geometry_offset']['y'] + box[1] + box[3] // 2
            else:
                x, y = target['x'] + 100, target['y'] + 180
            ws.send(pointer(0, x, y) + pointer(1, x, y) + pointer(0, x, y), 'actual RFB ' + kind + ' editor click')
            if kind == 'qt':
                wait(lambda: clients()['qt'].get('focused'), 'actual Qt editor focus')
            return int(x), int(y)

        def append(kind, text):
            before = clients()[kind]['text']
            ws.send(key(0xffe3, True) + key(0xff57, True) + key(0xff57, False) + key(0xffe3, False), 'actual RFB Control End')
            ws.send(b''.join(key(ord(char), True) + key(ord(char), False) for char in text), 'actual RFB text ' + text)
            wait(lambda: clients()[kind]['text'] == before + text, kind + ' exact text ' + text)
            clean()
            return before + text

        def queue():
            rfb = session['remote_exporter']['rfb_socket']
            raw = subprocess.check_output(['ss', '-xanepH', 'src', rfb], text=True, timeout=4)
            rows = []
            for line in raw.splitlines():
                if f'pid={exporter},' in line and ' ESTAB ' in line:
                    columns = line.split()
                    fd = int(re.search(r'pid=' + str(exporter) + r',fd=(\d+)', line)[1])
                    inode = str(unix_socket_inode(columns[5]))
                    assert os.readlink(f'/proc/{exporter}/fd/{fd}') == 'socket:[' + inode + ']'
                    rows.append({'recv_bytes': int(columns[2]), 'send_bytes': int(columns[3]), 'inode': inode,
                                 'fd': fd, 'peer_inode': str(unix_socket_inode(columns[7])), 'ss': line})
            assert len(rows) == 1, raw
            return rows[0]

        def pause_exporter():
            nonlocal stopped_exporter
            drained = wait(lambda: (value if (value := queue())['recv_bytes'] == 0 else None), 'exporter receive queue drained')
            send_signal(exporter, signal.SIGSTOP); stopped_exporter = True
            wait(lambda: identity(exporter)['state'] == 'T', 'private exporter stopped')
            assert queue()['recv_bytes'] == 0
            return drained

        def resume_exporter():
            nonlocal stopped_exporter
            send_signal(exporter, signal.SIGCONT); stopped_exporter = False

        def preserved_source():
            latest = read_json(run / 'session.json')
            assert latest['remote_input_source'] == source
            assert latest['remote_exporter'] == session['remote_exporter']
            assert identity(exporter)['start_ticks'] == result['exporter']['identity']['start_ticks']
            return latest

        def replacement_gateway(previous_pid):
            def check():
                latest = read_json(run / 'session.json')
                metadata = latest.get('remote') or {}
                return latest if metadata.get('pid') not in (None, previous_pid) and identity(metadata['pid']) else None
            latest = wait(check, 'new gateway process preserves old input source', 15)
            preserved_source()
            authenticate(latest['remote'])
            assert latest['remote']['source_epoch'] == source
            assert latest['remote']['exporter_pid'] == exporter
            return latest

        wait(lambda: window('qt') and window('gtk') and (run / 'gtk-geometry.json').exists(), 'actual Qt and GTK windows')
        shell_state = run / 'shell-state.json'
        wait(lambda: shell_state.is_file() and read_json(shell_state).get('switcher_ui', {}).get('dock_buttons'),
             'actual Shell Dock ready for input')
        authenticate(session['remote'])
        initial = phase('fenced', count=0, owner=True)
        assert initial['source_epoch'] == source
        assert session['remote']['source_epoch'] == source and session['remote']['exporter_pid'] == exporter
        forged = [request('register_remote_supervisor', source_epoch=source),
                  request('remote_input_source_failed', source_epoch=source, reason='exporter_exited')]
        assert all(reply['status'] == 'rejected' for reply in forged)
        assert remote() == initial
        record('supervised source starts fenced; a different same-user process cannot claim supervision or fail the source',
               initial=initial, supervisor=session['remote_supervisor'], rejected=forged)

        active = connect('first owner')
        click('gtk'); append('gtk', 'g')
        click('qt'); append('qt', 'n')
        record('authenticated gateway and actual modified exporter deliver native Qt and GTK text',
               lease=active, snapshot=snapshot('initial-text'))

        current_stage = 'old input in stopped exporter'
        ws.send(key(0xffeb, True) + key(0xff09, True) + key(0xff09, False), 'real held Super Tab preview')
        preview = wait(lambda: (value if (value := state()['switcher'])['active'] else None), 'actual keyboard switcher')
        assert preview['keyboard']
        selected = next(entry for entry in preview['entries'] if entry['id'] == preview['selected'])
        assert selected['window'] == window('gtk')['id']
        initial_queue = pause_exporter()
        payload = (key(0xffeb, False) + key(0xffeb, True) + key(0xff09, True) + key(0xff09, False) +
                   key(0xffeb, False) + key(ord('z'), True) + key(ord('z'), False))
        assert len(payload) == 56
        ws.send(payload, 'old Super release plus Super Tab release and z')
        queued = wait(lambda: (value if (value := queue())['recv_bytes'] == 56 else None), '56 obsolete bytes in exporter receive queue')
        assert queued['inode'] == initial_queue['inode'] and identity(exporter)['state'] == 'T'
        before = snapshot('old-56-bytes-queued')
        record('exact old 56-byte input is proven inside the paused exporter accepted socket',
               queued=queued, initial_queue=initial_queue, payload_sha256=hashlib.sha256(payload).hexdigest(), preview=preview)

        old_lease = browser_lease
        code, _, body = http('/disconnect', {'lease': old_lease})
        assert code == 202 and body['disconnecting']
        draining = phase('draining', count=0)
        withdrawn = clean(closed=True)
        gateway_draining = gateway_state()
        assert not gateway_draining['input_ready']
        assert websocket_status() in (409, 503)
        assert remote()['lease_generation'] == active['lease_generation']
        after_queue = queue()
        assert after_queue['inode'] == queued['inode'] and after_queue['recv_bytes'] == 56
        assert identity(exporter)['state'] == 'T'
        assert {k: v['text'] for k, v in clients().items()} == {k: v['text'] for k, v in before['clients'].items()}
        record('normal disconnect quarantines input before downstream drain and refuses a new grant',
               draining=draining, gateway=gateway_draining, withdrawn=withdrawn, still_queued=after_queue)

        resume_exporter()
        fenced = phase('fenced', count=1)
        clean(closed=True, physical=True)
        assert state()['switcher']['generation'] == preview['generation']
        assert {k: v['text'] for k, v in clients().items()} == {k: v['text'] for k, v in before['clients'].items()}
        next_lease = connect('after actual old-stream terminal')
        assert next_lease['lease_generation'] > active['lease_generation']
        click('qt'); append('qt', 'fresh')
        assert clients()['qt']['text'] == 'nfresh' and clients()['gtk']['text'] == 'g'
        record('actual exporter terminal fences all old input before a new lease accepts fresh text',
               fenced=fenced, next_lease=next_lease, snapshot=snapshot('old-input-excluded-new-text'))

        current_stage = 'stale HTTP operations'
        output_before = state()['outputs']
        remote_before = remote()
        stale = {}
        for route, data in [('/output', {'lease': old_lease, 'sequence': 99, 'width': 900, 'height': 650, 'scale': 1}),
                            ('/release', {'lease': old_lease}), ('/disconnect', {'lease': old_lease})]:
            code, _, body = http(route, data)
            assert code == 409 and body['error'] == 'stale_connection'
            stale[route] = {'status': code, 'body': body}
        assert http('/output?lease=' + old_lease)[0] == 409
        assert remote() == remote_before and state()['outputs'] == output_before
        output = output_before[0]
        code, _, current_output = http('/output?lease=' + browser_lease)
        assert code == 200 and current_output['output'] == output
        # The current lease must still be able to use the owner-bound route.
        code, _, accepted_output = http('/output', {'lease': browser_lease, 'sequence': 1,
                                                   'width': output['physical_width'], 'height': output['physical_height'],
                                                   'scale': output['scale']})
        assert code == 202
        append('qt', 's')
        record('old HTTP output and retirement requests cannot disturb the replacement lease',
               rejected=stale, current_output=accepted_output, remote_input=remote())

        current_stage = 'owner EOF before terminal with held input'
        x, y = click('qt')
        # Two non-repeating modifiers avoid conflating legitimate pre-retire
        # key repeat with obsolete exporter input during the pause.
        ws.send(key(0xffe1, True) + key(0xffe3, True) + pointer(1, x, y), 'hold actual Shift Control and pointer button')
        def held():
            value = metrics(); physical = host.read()
            return {'metrics': value, 'host_input': physical} if (value['keyboard_pressed_count'] >= 2 and
                       value['keyboard_forwarded_pressed_count'] >= 2 and value['pointer_buttons_pressed'] == 1 and
                       value['pointer_internal_pressed_count'] == 1 and value['keyboard_modifiers']['shift'] and
                       value['keyboard_modifiers']['ctrl'] and physical['buttons'] and len(physical['keys']) >= 2) else None
        held_state = wait(held, 'real held seat keys and button')
        queued = pause_exporter()
        held_text = clients()
        old_gateway, old_owner = gateway, remote()['owner_generation']
        expected_terminal = remote()['expected_terminal']
        send_signal(old_gateway, signal.SIGKILL)
        eof = phase('draining', count=expected_terminal - 1, owner=False)
        withdrawn = clean(closed=True)
        replacement = replacement_gateway(old_gateway)
        unavailable = gateway_state()
        assert not unavailable['input_ready'] and websocket_status() in (409, 503)
        assert remote()['owner_peer_id'] is None and remote()['phase'] == 'draining'
        assert identity(exporter)['state'] == 'T' and queue()['inode'] == queued['inode']
        record('gateway owner EOF withdraws held input before terminal; its replacement cannot grant early',
               before=held_state, after=withdrawn, eof=eof, gateway=unavailable, replacement_pid=replacement['remote']['pid'])

        resume_exporter()
        fenced = phase('fenced', count=expected_terminal)
        clean(closed=True, physical=True)
        assert {k: v['text'] for k, v in clients().items()} == {k: v['text'] for k, v in held_text.items()}
        resumed = connect('gateway recovery after owner EOF')
        assert resumed['owner_generation'] > old_owner
        preserved_source()
        click('gtk'); append('gtk', 'r')
        record('same exporter and source recover only after terminal; new owner input has neutral modifiers',
               fenced=fenced, resumed=resumed, snapshot=snapshot('owner-eof-recovered'))

        current_stage = 'terminal before owner EOF'
        expected_terminal = resumed['expected_terminal']
        code, _, _ = http('/disconnect', {'lease': browser_lease})
        assert code == 202
        marker_first = phase('fenced', count=expected_terminal, owner=True)
        clean(closed=True, physical=True)
        old_gateway, old_owner = gateway, marker_first['owner_generation']
        send_signal(old_gateway, signal.SIGKILL)
        replacement_gateway(old_gateway)
        marker_replacement = phase('fenced', count=expected_terminal, owner=True)
        assert marker_replacement['owner_generation'] > old_owner
        preserved_source()
        resumed = connect('gateway recovery after earlier terminal')
        click('gtk'); append('gtk', 'm')
        record('terminal before owner EOF remains fenced across gateway restart and permits exactly a new owner lease',
               before=marker_first, after=marker_replacement, resumed=resumed, clients=clients())

        current_stage = 'exporter death permanently blocks source'
        before_death = clients()
        source_metadata = read_json(run / 'session.json')['remote_exporter']
        send_signal(exporter, signal.SIGKILL)
        blocked = phase('blocked')
        assert blocked['blocked_reason'] == 'exporter_exited'
        clean(closed=True)
        assert select.select([pidfds[exporter]], [], [], 0)[0]
        before_restart = read_json(run / 'session.json')
        send_signal(session['session_pid'], signal.SIGRTMIN)
        def restart_handled():
            latest = read_json(run / 'session.json')
            return latest if latest['remote_restart_requests'] > before_restart['remote_restart_requests'] else None
        after_restart = wait(restart_handled, 'explicit gateway recovery reports permanently failed source')
        assert after_restart['remote_restart_request_outcome'] == 'source_blocked'
        assert after_restart['remote_status'] == 'source_blocked' and after_restart['remote'] is None
        assert after_restart['remote_restarts'] == before_restart['remote_restarts']
        assert remote()['phase'] == 'blocked' and remote()['blocked_reason'] == 'exporter_exited'
        assert after_restart['remote_input_source'] == source and after_restart['remote_exporter'] == source_metadata
        assert {k: v['text'] for k, v in clients().items()} == {k: v['text'] for k, v in before_death.items()}
        record('exporter death permanently blocks this source and explicit gateway recovery cannot replace or reopen it',
               blocked=blocked, restart=after_restart, unchanged_application_text={k:v['text']for k,v in clients().items()}, snapshot=snapshot('permanent-source-failure'))
        capture(session['display'], session['xauthority'], case / 'final.png', session['host_window'])
        result['passed'] = True
    except BaseException:
        result.update(passed=False, failed_stage=current_stage, error=traceback.format_exc())
        print(result['error'], flush=True)
        if control:
            try:
                result['failure_state'] = control.state()['state']
                result['failure_metrics'] = control.request('metrics')
                result['failure_clients'] = clients()
                result['failure_manifest'] = read_json(run / 'session.json')
            except Exception as error:
                result['failure_snapshot_error'] = repr(error)
        if session:
            try:
                capture(session['display'], session['xauthority'], case / 'failure.png', session['host_window'])
            except Exception as error:
                result['capture_error'] = repr(error)
    finally:
        if stopped_exporter:
            try:
                send_signal(exporter, signal.SIGCONT)
            except ProcessLookupError:
                pass
        for connection in sockets:
            connection.close()
        result['websocket_readers_stopped'] = all(not connection.thread.is_alive() for connection in sockets)
        if host:
            host.close()
        if control:
            control.close()
        if process and process.poll() is None:
            gather(process.pid)
            if session:
                send_signal(session['session_pid'], signal.SIGTERM)
            else:
                process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait(timeout=3)
                result['supervisor_forced'] = True
        forced = []
        for pid, fd in pidfds.items():
            if not select.select([fd], [], [], 0)[0]:
                forced.append(pid); signal.pidfd_send_signal(fd, signal.SIGTERM)
        deadline = time.monotonic() + 3
        while any(not select.select([fd], [], [], 0)[0] for fd in pidfds.values()) and time.monotonic() < deadline:
            time.sleep(.02)
        for fd in pidfds.values():
            if not select.select([fd], [], [], 0)[0]:
                signal.pidfd_send_signal(fd, signal.SIGKILL); select.select([fd], [], [], 2)
        remaining = [pid for pid, fd in pidfds.items() if not select.select([fd], [], [], 0)[0]]
        for fd in pidfds.values():
            os.close(fd)
        result['owned_processes'] = list(owned.values())
        result['cleanup'] = {'supervisor_exit': process.returncode if process else None, 'forced_processes': forced,
                             'remaining_processes': remaining, 'runtime_removed': not session or not Path(session['runtime']).exists(),
                             'display_paths_removed': all(not path.exists() for path in display_paths)}
        result['source_sha256_end'] = source_hashes()
        result['sources_unchanged'] = result['source_sha256'] == result['source_sha256_end']
        result['remote_regular_files_after'] = remote_regular_files()
        result['remote_regular_files_unchanged'] = result['remote_regular_files_before'] == result['remote_regular_files_after']
        result['remote_regular_files_added'] = sorted(set(result['remote_regular_files_after']) - set(result['remote_regular_files_before']))
        result['remote_regular_files_removed'] = sorted(set(result['remote_regular_files_before']) - set(result['remote_regular_files_after']))
        result['artifact_sha256_end'] = {path: digest(path) if Path(path).is_file() else None for path in immutable_files}
        result['artifacts_unchanged'] = immutable_files == result['artifact_sha256_end']
        result['reference_processes_after'] = {pid: identity(int(pid)) for pid in result['reference_processes']}
        result['reference_processes_unchanged'] = all(
            result['reference_processes_after'][pid] is not None
            and result['reference_processes_after'][pid]['start_ticks'] == before['start_ticks']
            for pid, before in result['reference_processes'].items())
        result['passed'] = bool(result.get('passed') and result['sources_unchanged'] and result['artifacts_unchanged'] and
                                result['remote_regular_files_unchanged'] and
                                result['reference_processes_unchanged'] and result['websocket_readers_stopped'] and
                                not remaining and not forced and result['cleanup']['supervisor_exit'] == 0 and
                                result['cleanup']['runtime_removed'] and result['cleanup']['display_paths_removed'])
        save()
        print(json.dumps({'directory': str(case), 'passed': result['passed'], 'checks': len(result['checks']),
                          'sources_unchanged': result['sources_unchanged'], 'artifacts_unchanged': result['artifacts_unchanged'],
                          'remote_regular_files_unchanged': result['remote_regular_files_unchanged'],
                          'cleanup': result['cleanup']}, indent=2))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--supervisor-parent':
        raise SystemExit(supervisor_parent(sys.argv[2]))
    raise SystemExit(main())
