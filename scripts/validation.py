from contextlib import contextmanager, ExitStack, suppress
import hashlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


PRIVATE_BROWSER_IME_COMMAND = (
    '/usr/bin/fcitx5', '-D', '--ui=classicui',
    '--disable=wayland,waylandim,notifications,notificationitem',
)


def _identity(value):
    return [value.st_dev, value.st_ino, value.st_uid]


def path_identity(path):
    try:
        return _identity(path.lstat())
    except FileNotFoundError:
        return None


def x11_display_paths(display):
    number = int(display.removeprefix(':').partition('.')[0])
    return Path(f'/tmp/.X11-unix/X{number}'), Path(f'/tmp/.X{number}-lock')


@contextmanager
def pin_paths(paths):
    """Keep old inodes allocated without keeping the socket or lock active."""
    with ExitStack() as pins:
        records = {}
        for path in paths:
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
            pins.callback(os.close, fd)
            records[path] = _identity(os.fstat(fd))
        yield records


def focus_control_center(send, panel):
    """Reach Control Center on current panels and older installed bundles."""
    send('key', 'End')
    def last_header():
        view = panel()
        for key in ('clock_geometry', 'control_button', 'notification_button'):
            if view.get(key, {}).get('focused'):
                return key
    if wait(last_header, 'End reaches the last status button') != 'control_button':
        send('key', 'Left')
    wait(lambda: panel().get('control_button', {}).get('focused'), 'keyboard selects Controls')


def wait(check, description, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.05)
    raise AssertionError(f"Timed out: {description}")


@contextmanager
def paused_process(pid):
    with os.fdopen(os.pidfd_open(pid), 'rb') as process:
        signal.pidfd_send_signal(process.fileno(), signal.SIGSTOP)
        try:
            wait(lambda: Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].startswith('T '),
                 'the private session process is stopped', 3)
            yield process.fileno()
        finally:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(process.fileno(), signal.SIGCONT)


def upstream_qt_mappings(pid, libraries=None):
    from qt_runtime import PLUGIN_PATH, runtime_libraries

    if libraries is None:
        libraries = runtime_libraries()
    expected = [libraries/'libQt6Gui.so.6', libraries/'libQt6WaylandClient.so.6',
                libraries.parent/PLUGIN_PATH]
    mapped = set()
    for line in Path(f'/proc/{pid}/maps').read_text().splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) == 6 and fields[5].startswith('/'):
            mapped.add(Path(fields[5]))
    result = {}
    for path in expected:
        resolved = path.resolve(strict=True)
        matches = {item for item in mapped if item.name == path.name or item.name.startswith(path.name + '.')}
        assert matches == {resolved}, (path.name, matches)
        result[path.name] = str(resolved)
    return result


def portal_launch_is_queued(backend_pid):
    command = Path('/proc', str(backend_pid), 'cmdline').read_bytes().split(b'\0')
    descriptor = command[command.index(b'--open-uri-fd')+1].decode()
    inode = Path('/proc', str(backend_pid), 'fd', descriptor).stat().st_ino

    def queued():
        rows = subprocess.check_output(['ss', '-xanH'], text=True, timeout=3).splitlines()
        return any(fields[0] == 'u_seq' and fields[-1] == str(inode) and int(fields[2]) > 0
                   for fields in map(str.split, rows))
    return queued


def run_bundle_cases(report, bundle, cases):
    """Run one lane of isolated verifiers and record the exact commands and scripts."""
    directory = Path(__file__).resolve().parent
    results = []
    for key, verifier, options in cases:
        script = directory/verifier
        argv = [sys.executable, '-B', str(script), *options, *bundle]
        verifier_sha256 = hashlib.sha256(script.read_bytes()).hexdigest()
        log = report/f'{key}.log'
        started = time.monotonic()
        with log.open('xb') as out:
            process = subprocess.run(argv, cwd=directory.parent, stdout=out, stderr=subprocess.STDOUT, check=False)
        results.append(dict(case=key, command=argv, exit_code=process.returncode, log=log.name,
                            verifier_sha256=verifier_sha256, seconds=round(time.monotonic()-started, 3)))
        print(f'{key} {"passed" if process.returncode == 0 else "failed"}', flush=True)
    return results


@contextmanager
def owned_process(*args, stop_timeout=3, **kwargs):
    process = subprocess.Popen(*args, **kwargs)
    try:
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=stop_timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
