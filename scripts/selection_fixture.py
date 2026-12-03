"""Build/control the native byte-exact clipboard fixture in a private Luma session.

Commands are whitespace-delimited; MIME types and file paths may not contain
whitespace. Source files must remain unchanged until their sends finish. `seq`
acknowledges command processing; `sync_seq` also acknowledges a Wayland barrier.
Receive files contain raw bytes, including NULs, and close only at EOF/cancel.
`send.bytes` is cumulative; `send.transfers` identifies individual source
generations and retains the latest 16 sends. No text decoding occurs in the C
client. All clipboard FD reads/writes are nonblocking and have a per-loop budget.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]


def build_client(build_dir):
    """Return the compiled client path; reuse the repository's fixed Wayland SDK."""
    build = Path(build_dir).resolve()
    build.mkdir(parents=True, exist_ok=True, mode=0o700)
    scanner = ROOT / '.local/sysroot/usr/bin/wayland-scanner'
    protocol_dir = ROOT / '.local/qt-sdk/share/qt6/wayland/protocols'
    protocols = {
        'xdg-shell': protocol_dir / 'xdg-shell/xdg-shell.xml',
        'primary-selection': protocol_dir / 'wp-primary-selection/wp-primary-selection-unstable-v1.xml',
        'text-input': protocol_dir / 'text-input/v3/text-input-unstable-v3.xml',
    }
    source = ROOT / 'tests/clients/selection_protocol.c'
    for name, protocol in protocols.items():
        for mode, suffix in [('client-header', '-client.h'), ('private-code', '.c')]:
            subprocess.run([str(scanner), mode, str(protocol), str(build / (name + suffix))], check=True)
    binary = build / 'selection-protocol'
    subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-I' + str(ROOT / '.local/sysroot/usr/include'), '-I' + str(build),
                    str(source), *(str(build / (name + '.c')) for name in protocols), '-l:libwayland-client.so.0',
                    '-o', str(binary)], check=True)
    evidence = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in [source, Path(__file__), *protocols.values()]}
    (build / 'selection-build.json').write_text(json.dumps({
        'source_sha256': evidence, 'client_sha256': hashlib.sha256(binary.read_bytes()).hexdigest(),
    }, indent=2) + '\n')
    return binary


class SelectionFixture:
    """A single test client; this class never starts/stops the compositor session."""
    def __init__(self, binary, session, run_dir, *, name='selection', debug=False, app_id=None, text_input=False,
                 fixed_size=None):
        runtime = Path(session['runtime'])
        if not runtime.is_dir() or not runtime.name.startswith('luma-'):
            raise ValueError('A live private Luma session runtime is required')
        if Path(name).name != name or not name:
            raise ValueError('name must be a single filename component')
        run = Path(run_dir)
        run.mkdir(parents=True, exist_ok=True)
        self.path = run / f'{name}.json'
        if self.path.exists():
            raise FileExistsError(self.path)
        self.log_path = run / f'{name}.log'
        environment = dict(os.environ, XDG_RUNTIME_DIR=str(runtime),
                           WAYLAND_DISPLAY=session['wayland_display'],
                           LUMA_SELECTION_PROTOCOL_LOG=str(self.path.resolve()))
        if debug:
            environment['WAYLAND_DEBUG'] = 'client'
        if app_id is not None:
            environment['LUMA_SELECTION_APP_ID'] = app_id
        if text_input:
            environment['LUMA_SELECTION_TEXT_INPUT'] = '1'
        if fixed_size is not None:
            environment['LUMA_SELECTION_FIXED_SIZE'] = '{}x{}'.format(*fixed_size)
        with self.log_path.open('xb') as log:
            self.process = subprocess.Popen([str(Path(binary).resolve())], env=environment,
                                            stdin=subprocess.PIPE, stdout=log, stderr=log,
                                            start_new_session=True)
        self.seq = 0

    def state(self):
        if self.process.poll() is not None:
            raise RuntimeError(f'selection client exited {self.process.returncode}; see {self.log_path}')
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}

    def wait(self, predicate, description='selection state', timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.state()
            value = predicate(state)
            if value:
                return value
            time.sleep(.01)
        raise AssertionError(f'Timed out: {description}; last state: {self.state()}')

    def command(self, *parts, timeout=10):
        """Send tokens or one complete line; return the acknowledged snapshot."""
        if len(parts) == 1:
            line = str(parts[0])
        else:
            values = list(map(str, parts))
            if any(not value or any(char.isspace() for char in value) for value in values):
                raise ValueError('Command arguments cannot contain whitespace')
            line = ' '.join(values)
        if not line or '\n' in line or '\r' in line or '\0' in line or len(line.encode()) >= 8191:
            raise ValueError('Invalid or oversized command line')
        if line == 'quit':
            self.close(timeout=timeout)
            return None
        self.seq += 1
        self.process.stdin.write((line + '\n').encode())
        self.process.stdin.flush()
        def acknowledged(state):
            if state.get('seq', -1) < self.seq:
                return False
            if line == 'sync' and state.get('sync_seq', -1) < self.seq:
                return False
            return state
        state = self.wait(acknowledged, line, timeout)
        if state.get('command_error'):
            raise AssertionError(f'{line}: {state["command_error"]}')
        return state

    def close(self, timeout=5):
        if self.process.poll() is None:
            try:
                self.process.stdin.write(b'quit\n')
                self.process.stdin.flush()
                self.process.wait(timeout=timeout)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
        self.process.stdin.close()
        return self.process.returncode

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-dir', type=Path, default=ROOT / '.local/build-selection-protocol')
    args = parser.parse_args()
    print(build_client(args.build_dir))
