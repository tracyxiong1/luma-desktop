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


def verifier_session_env(environment=None):
    """For a session exec'd directly by this verifier, with no intermediate parent."""
    child = dict(os.environ if environment is None else environment)
    child['LUMA_VERIFIER_PID'] = str(os.getpid())
    return child


def verification_root(repo_root):
    """Match the paths seen by apps even when a checkout shares .local.

    Resolve only the parent. Symlinks created inside a test are part of the
    file and portal operations under test and must keep their original names.
    """
    return (repo_root/'.local/verification').resolve()


def session_python(product):
    """The supervisor imports the relocated package when launched from a bundle."""
    return str(product/'.local/venv/bin/python') if (product/'bundle.json').is_file() else '/usr/bin/python3'


def trash_monitor_sources(product):
    """Older monitors use the already recorded files/trash_entries.py implementation."""
    if b'luma.files.mounts' not in (product/'files/trash_monitor.py').read_bytes():
        return ()
    folder = product/'src/luma/files'
    if (product/'bundle.json').is_file():
        folder, = product.glob('.local/venv/lib/python*/site-packages/luma/files')
    return tuple(str((folder/name).relative_to(product)) for name in ('directory.py', 'mounts.py'))


def supervised_shell_entry(product):
    """Use the archived revision's Shell entry. Notes still starts main.py directly."""
    return 'shell/launch.py' if (product/'shell/launch.py').is_file() else 'shell/main.py'


def shell_receipts_source(product):
    """Find the actual bridge in a source tree, a relocated bundle or an older release."""
    choices = [product/'shell/input_receipts.py']
    if (product/'bundle.json').is_file():
        choices.extend(product.glob('.local/venv/lib/python*/site-packages/luma/shell/input_receipts.py'))
    else:
        choices.append(product/'src/luma/shell/input_receipts.py')
    source, = (path for path in choices if path.is_file())
    return str(source.relative_to(product))


def verification_path(repo_root, path):
    """Use the checkout-relative spelling in the evidence index."""
    return str(Path('.local/verification') / path.relative_to(verification_root(repo_root)))


def source_digests(checkout, product, *, drivers, runtime):
    """Record the verifier that ran and the product it actually launched."""
    if set(drivers).intersection(runtime):
        raise ValueError('Ambiguous verification and product source paths')
    return {name: hashlib.sha256((root/name).read_bytes()).hexdigest()
            for root, names in ((checkout, drivers), (product, runtime)) for name in names}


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


def display_retired(paths, *, count=1):
    # Other tests can acquire this display number between Xvfb exiting and
    # the supervisor returning. Compare both pinned inodes, never unlink them.
    observed = {str(path): dict(before=before, after=path_identity(path)) for path, before in paths.items()}
    complete = count > 0 and len(paths) == 2 * count
    return complete and all(p['after'] != p['before'] for p in observed.values()), observed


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


def config_monitor(pid, directory):
    """Observe the original frontend's kernel watches without allocating another instance."""
    info = Path('/proc', str(pid), 'fdinfo')
    try:
        directory_stat = directory.stat()
        # fdinfo uses the kernel's 12-bit major and 20-bit minor device encoding.
        device = os.major(directory_stat.st_dev) << 20 | os.minor(directory_stat.st_dev)
        identity = f'ino:{directory_stat.st_ino:x} sdev:{device:x} '
        watches = []
        for descriptor in info.iterdir():
            try:
                records = descriptor.read_text().splitlines()
            except FileNotFoundError:
                continue  # A descriptor was closed during enumeration.
            watches.extend(line for line in records if line.startswith('inotify wd:'))
    except OSError as error:
        return dict(pid=pid, error=error.strerror)
    return dict(pid=pid, watches=len(watches), config_directory_watched=any(identity in row for row in watches))


def add_chooser_runtime_check(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--expect-stock-qt', dest='chooser_runtime', action='store_const', const='upstream',
                       help='verify that the application chooser maps Qt from the wheel')
    group.add_argument('--expect-luma-qt', dest='chooser_runtime', action='store_const', const='luma',
                       help='verify that the application chooser maps the selected Luma runtime')


def chooser_libraries(args, product):
    if args.chooser_runtime == 'upstream':
        libraries, = product.glob('.local/venv/lib/python*/site-packages/PySide6/Qt/lib')
        return libraries
    if args.chooser_runtime == 'luma':
        from qt_runtime import PREFIX, PREFIX_ENV
        prefix = product/'.local/qt-wayland' if args.installed_bundle else Path(os.environ.get(PREFIX_ENV) or PREFIX)
        return prefix/'lib'
    return None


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


def unix_socket_inode(field):
    """Some ss builds print a UNIX socket's unsigned inode as signed int32."""
    inode = int(field)
    if inode < -(1 << 31):
        raise ValueError('Invalid UNIX socket inode')
    return inode + (1 << 32) if inode < 0 else inode


def _queued_portal_packet(rows, inode):
    for fields in map(str.split, rows):
        if len(fields) < 8 or fields[:2] != ['u_seq', 'ESTAB']:
            continue
        # Both ends of the private socketpair are unnamed. Ignore other
        # processes' named addresses, which can include spaces.
        if fields[4] == fields[6] == '*' and int(fields[2]) > 0 and unix_socket_inode(fields[7]) == inode:
            return True
    return False


def portal_launch_is_queued(backend_pid):
    command = Path('/proc', str(backend_pid), 'cmdline').read_bytes().split(b'\0')
    descriptor = command[command.index(b'--open-uri-fd')+1].decode()
    inode = Path('/proc', str(backend_pid), 'fd', descriptor).stat().st_ino

    def queued():
        rows = subprocess.check_output(['ss', '-xanH'], text=True, timeout=3).splitlines()
        return _queued_portal_packet(rows, inode)
    return queued


@contextmanager
def check_installation_on_exit(result, releases, expected):
    """Revalidate after desktop teardown, including a failed session check."""
    bundle = result['installed_bundle']
    try:
        yield
    finally:
        try:
            bundle['sealed_after_run'] = releases.validate(bundle['name']) == expected
        except Exception as error:
            # Keep the original failure and avoid including private paths in the report.
            bundle['sealed_after_run'] = False
            bundle['validation_error'] = type(error).__name__
    # An exception from the session propagates directly after the finally block.
    assert bundle['sealed_after_run'], 'installed bundle did not pass revalidation'


def record_bundle_seal(result, store, name, root, manifest):
    """Retain the original test failure and also report a failed post-run seal."""
    from releasectl import Releases

    try:
        result['sealed_after_run'] = Releases(Path(store)).validate(name) == (root, manifest)
    except (OSError, ValueError) as error:
        result.update(sealed_after_run=False, seal_error=str(error))
    if not result['sealed_after_run']:
        result['passed'] = False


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


class DesktopTarget:
    """Launch the checkout or a named sealed release using the same desktop fixture."""

    def __init__(self, helpers, bundle):
        self.root = Path(__file__).resolve().parents[1]
        self.start = helpers['launch']
        self.manifest = None
        if bundle:
            from releasectl import Releases

            self.root, self.manifest, self.start = helpers['installed_launch'](*bundle)
            self.releases = Releases(Path(bundle[0]))
            self.name = bundle[1]
            self.libraries, = self.root.glob('.local/venv/lib/python*/site-packages/PySide6/Qt/lib')

    def sources(self, paths):
        checkout = Path(__file__).resolve().parents[1]
        hashes = {}
        for path in paths:
            relative = path.relative_to(checkout)
            # Fixture clients and verification scripts are built/run by the checkout.
            fixture = path.name.startswith('verify-') or relative.parts[0] == 'tests' or path.name == 'validation_compact.py'
            source = path if fixture else self.root/relative
            hashes[str(relative)] = hashlib.sha256(source.read_bytes()).hexdigest()
        return hashes

    @contextmanager
    def launch(self, *args, **kwargs):
        with self.start(*args, **kwargs) as (process, session):
            if self.manifest:
                binary = self.root/'target'/self.manifest['profile']/'luma-compositor'
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve() == binary
                with binary.open('rb') as stream:
                    assert hashlib.file_digest(stream, 'sha256').hexdigest() == session['compositor_build']['sha256']
                session = dict(session, verification_qt_libraries=self.libraries)
            yield process, session

    def check_seal(self, result):
        if self.manifest:
            result['bundle'] = {key: self.manifest[key] for key in ('name', 'commit', 'payload')}
            result['sealed_after_run'] = self.releases.validate(self.name) == (self.root, self.manifest)
            assert result['sealed_after_run']
