"""Assemble an isolated preview from a trusted local toolchain and locked dependencies."""
from contextlib import contextmanager
import ctypes
import hashlib
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time

from dev_workspace import lock, private, remove_tree
from font_profile import validate as verify_fonts
from qt_runtime import BUILD_INPUTS
from terminal_session import verify_vte_terminal


PYTHON = '/usr/bin/python3'
REQUIREMENTS = ('shell/requirements.txt', 'shell/search-requirements.txt',
                'dependencies/remote-test-requirements.txt', 'dependencies/preview/python-requirements.txt')
SDK_INPUTS = (*BUILD_INPUTS, 'rust-toolchain.toml', *REQUIREMENTS,
              'dependencies/preview/source.json', 'dependencies/portal/source.json',
              'dependencies/fonts/source.json', 'dependencies/terminal-vte-packages.sha256',
              'dependencies/compat-packages.sha256', 'dependencies/remote-packages.sha256')
SHARED = ('venv', 'cargo', 'rustup', 'compat', 'qt-wayland', 'portal-runtimes', 'preview-runtimes',
          'remote-debs', 'downloads', 'fonts-current')
IMPORT = ('venv', 'terminal-vte', 'preview-runtimes', 'portal-runtimes', 'remote-debs',
          'cargo/bin', 'rustup/toolchains', 'fonts-current')


def environment():
    # A shell sourced in another worktree must not select that worktree's Qt, output or verifier.
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(('LUMA_', 'CARGO_', 'RUST', 'PYTHON', 'LD_', 'PKG_CONFIG'))
           and name not in ('VIRTUAL_ENV', 'LIBRARY_PATH')}
    path = os.environ.get('PATH', os.defpath).split(os.pathsep)
    if old := os.environ.get('LUMA_ENV_ROOT'):
        path = [item for item in path if not Path(item).is_relative_to(Path(old)/'.local')]
    return dict(env, PATH=os.pathsep.join(path), PYTHONDONTWRITEBYTECODE='1')


def build_environment():
    # Leave room for a live, software-rendered preview on smaller CPU sets.
    available = max(1, len(os.sched_getaffinity(0)) - 1)
    env = environment()
    for name, maximum in (('CARGO_BUILD_JOBS', 8), ('LUMA_QT_BUILD_JOBS', 6)):
        value = os.environ.get(name, '')
        limit = min(available, maximum)
        if value.isascii() and value.isdecimal() and 0 < int(value) < limit:
            limit = int(value)
        env[name] = str(limit)
    return env


@contextmanager
def defer_interrupts():
    # Do not interrupt Popen before we own its PID, or a shutdown already in progress.
    # Blocking the signals across exec would also mask them in the build workers.
    pending = []
    previous = {sig: signal.signal(sig, lambda signum, _: pending.append(signum))
                for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if pending:
        raise KeyboardInterrupt


def session_workers(session):
    # The per-thread procfs children file is optional. Usually there is no child
    # left and waitid lets us avoid walking /proc altogether.
    flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
    try:
        os.waitid(os.P_ALL, 0, flags)
    except ChildProcessError:
        return
    for entry in Path('/proc').iterdir():
        if not entry.name.isdecimal():
            continue
        pid = int(entry.name)
        try:
            # Only an unreaped child of this single-threaded launcher can match.
            os.waitid(os.P_PID, pid, flags)
        except ChildProcessError:
            continue
        if os.getsid(pid) == session:
            yield pid


def finish_command(child, interrupted):
    if interrupted:
        # waitid kept the group leader reserved, even if the shell has exited.
        os.killpg(child.pid, signal.SIGTERM)
        time.sleep(1)
        os.killpg(child.pid, signal.SIGKILL)
    child.wait()
    # Ninja creates separate process groups for compiler jobs. After their parents exit
    # we adopt these workers. Reap only children of this session, including nested jobs.
    while workers := list(session_workers(child.pid)):
        for pid in workers:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


def run(root, *command, env=None, check=True, **kwargs):
    # Linux PR_GET_CHILD_SUBREAPER / PR_SET_CHILD_SUBREAPER, scoped to this command.
    libc = ctypes.CDLL(None)
    previous = ctypes.c_int()
    child = None
    completed = False
    if libc.prctl(37, ctypes.byref(previous), 0, 0, 0) or libc.prctl(36, 1, 0, 0, 0):
        raise RuntimeError('Cannot supervise build workers.')
    try:
        with defer_interrupts():
            child = subprocess.Popen(command, cwd=root, env=env or environment(), start_new_session=True, **kwargs)
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        completed = True
    finally:
        with defer_interrupts():
            try:
                if child is not None:
                    finish_command(child, not completed)
            finally:
                libc.prctl(36, previous.value, 0, 0, 0)
    if check and child.returncode:
        raise subprocess.CalledProcessError(child.returncode, command)
    return child.returncode


def runtime_key(root):
    digest = hashlib.sha256(b'luma-dev-runtime-v2')
    for name in SDK_INPUTS:
        digest.update(name.encode() + b'\0' + hashlib.sha256((root/name).read_bytes()).digest())
    return digest.hexdigest()[:24]


def copy(source, target):
    shutil.copytree(source.resolve(strict=True), target, symlinks=True,
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))


def matches(archive, checksum):
    with archive.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest() == checksum


def packages(root, depot, group, destination):
    for line in (root/f'dependencies/{group}-packages.sha256').read_text().splitlines():
        checksum, name = line.split()
        name = name.removeprefix('./')
        if Path(name).name != name:
            raise ValueError(f'Invalid package path in {group}')
        archive = depot / name
        if not matches(archive, checksum):
            raise ValueError(f'Package differs from lock: {name}')
        if not name.startswith('libvncserver-dev_'):
            run(root, 'dpkg-deb', '-x', archive, destination)


def select_qt(root, source):
    # Use the candidate's own code and bindings to validate each prefix, without activating it.
    prefixes = [source/'qt-wayland', *sorted((source/'qt-wayland-builds').glob('build-*/runtime'), reverse=True)]
    for prefix in prefixes:
        if (prefix/'build.json').is_file():
            status = run(root, PYTHON, '-B', 'scripts/qt_runtime.py', check=False,
                         env=dict(environment(), LUMA_QT_RUNTIME_PREFIX=str(prefix.resolve())),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if status == 0:
                return prefix
    raise ValueError('No compatible Qt runtime. Run ./luma dev setup --bootstrap.')


def seed(root, source, sdk):
    """Import selected dependencies only. Never copy a profile, Cargo credentials or release store."""
    for name in IMPORT:
        copy(source/name, sdk/name)
    if (source/'downloads/locker-headers').exists():
        copy(source/'downloads/locker-headers', sdk/'downloads/locker-headers')
    registry = source/'cargo/registry'
    if registry.is_dir():
        copy(registry, sdk/'cargo/registry')
    (sdk/'downloads').mkdir(exist_ok=True)
    shutil.copyfile(source/'rustup/settings.toml', sdk/'rustup/settings.toml')
    verify_fonts(sdk/'fonts-current')
    packages(root, source/'debs', 'native', sdk/'sysroot')
    packages(root, source/'compat-debs', 'compat', sdk/'compat')
    packages(root, sdk/'remote-debs', 'remote', sdk/'remote')
    # Check the new environment before publishing it for other worktrees.
    (root/'.local/venv').symlink_to(sdk/'venv')
    copy(select_qt(root, source), sdk/'qt-wayland')
    (root/'.local/venv').unlink()


def verify_tools(root):
    pins = [line.split()[0] for file in REQUIREMENTS for line in (root/file).read_text().splitlines()
            if line.strip() and not line.startswith(('#', '-r '))]
    run(root, root/'.local/venv/bin/python', '-I', '-B', '-c', """
from importlib.metadata import version
import sys
for pin in sys.argv[1:]:
    name, expected = pin.split('==')
    if version(name) != expected:
        sys.exit(f'Expected {pin}. Run ./luma dev setup --bootstrap with an empty runtime cache.')
""", *pins)
    env = dict(environment(), RUSTUP_AUTO_INSTALL='0', CARGO_HOME=str(root/'.local/cargo'),
               RUSTUP_HOME=str(root/'.local/rustup'))
    run(root, root/'.local/cargo/bin/rustc', '--version', env=env, stdout=subprocess.DEVNULL)


def materialize(root, sdk):
    local = root/'.local'
    local.mkdir(exist_ok=True)
    for name in SHARED:
        (local/name).symlink_to(sdk/name)
    for name in ('sysroot', 'terminal-vte', 'remote'):
        copy(sdk/name, local/name)
    verify_tools(root)
    verify_vte_terminal(root)
    for script in (['qt_runtime.py'], ['launcher_pinyin.py'], ['bootstrap-preview.py', '--check'],
                   ['bootstrap-portal.py', '--check']):
        run(root, PYTHON, 'scripts/'+script[0], *script[1:], stdout=subprocess.DEVNULL)
    run(root, PYTHON, 'scripts/build-headless-capture.py', stdout=subprocess.DEVNULL)


def bootstrap_runtime(root, source, runtimes):
    # Keep bootstrap's absolute symlinks intact until import is complete.
    checkout = root.parent/'bootstrap'
    copy(root, checkout)
    # The large Qt sources are also useful after a failed build or a dependency update.
    # Never share partial downloads or write into an existing checkout's download folder.
    archives = private(runtimes/'qt-archives')
    downloads = private(checkout/'.local/downloads')
    sources = {}
    for line in (checkout/'dependencies/qt-wayland-sources.sha256').read_text().splitlines():
        sha, name = line.split()
        if Path(name).name != name or len(sha) != 64 or not all(c in '0123456789abcdef' for c in sha):
            raise ValueError('Invalid Qt archive lock.')
        archive = downloads/name
        sources[archive] = archives/sha
        for candidate in (archives/sha, source/'downloads'/name):
            if candidate.is_file() and matches(candidate, sha):
                shutil.copyfile(candidate, archive)
                break
    try:
        for command in (['scripts/bootstrap.sh', '--dev-preview'], ['scripts/bootstrap-remote.sh'],
                        [PYTHON, 'scripts/bootstrap-fonts.py']):
            run(checkout, *command, env=build_environment())
    finally:
        for archive, cached in sources.items():
            if archive.is_file() and not archive.is_symlink() and matches(archive, cached.name):
                os.replace(archive, cached)
    return checkout/'.local'


def provision(workspace, root, *, donor=None, bootstrap=False, optional=False):
    key = runtime_key(root)
    runtimes = private(workspace.shared/'runtimes')
    sdk = runtimes/key
    with lock(runtimes/f'{key}.lock', wait=True):
        if not sdk.exists():
            source = (donor.expanduser().resolve() if donor else workspace.primary())/'.local'
            if bootstrap:
                print('Preparing locked dependencies in the development cache…', flush=True)
                source = bootstrap_runtime(root, source, runtimes)
            if (not (source/'venv/bin/python').is_file()
                    or not all((source/name).is_dir() for name in (*IMPORT, 'debs', 'compat-debs'))):
                if optional:
                    return None
                raise ValueError('Run ./luma dev setup --bootstrap or ./luma dev setup --from PATH '
                                 'with a prepared, trusted checkout.')
            print('Preparing the shared development runtime…', flush=True)
            (root/'.local').mkdir(exist_ok=True)
            stage = Path(tempfile.mkdtemp(dir=runtimes, prefix='building-'))
            try:
                seed(root, source, stage)
                materialize(root, stage)
                stage.rename(sdk)
                for name in SHARED:
                    (root/'.local'/name).unlink()
                    (root/'.local'/name).symlink_to(sdk/name)
            finally:
                remove_tree(stage)
            return sdk
    materialize(root, sdk)
    return sdk


def build(workspace, root, profile, *, sccache=False):
    # The release builder mirrors actual source (including dirty edits), serializes Cargo
    # and copies the executable while locked. Never point it at the release producer.
    env = dict(build_environment(), CARGO_PROFILE_DEV_DEBUG='0', RUSTUP_AUTO_INSTALL='0',
               CARGO_TARGET_DIR=str(root/'target'))
    if sccache:
        wrapper = shutil.which('sccache')
        if not wrapper:
            raise ValueError('Install sccache on PATH or omit --sccache.')
        env['RUSTC_WRAPPER'] = wrapper
    run(root, PYTHON, 'scripts/bootstrap-smithay.py', stdout=subprocess.DEVNULL)
    cache = private(workspace.shared/'builds')/profile
    log = root.parent/'build.log'
    print(f'Checking {profile} build in {cache}…', flush=True)
    with log.open('xb') as stream:
        try:
            run(root, 'bash', '-c', 'source scripts/env.sh && exec "$@"', 'luma-dev',
                PYTHON, 'scripts/build_release_cargo.py', '--cache', cache,
                *(['--release'] if profile == 'release' else []), env=env,
                stdout=stream, stderr=subprocess.STDOUT)
        except subprocess.CalledProcessError:
            raise RuntimeError(f'Build failed. Inspect the private log at {log}') from None
    with (root/'target'/profile/'luma-compositor').open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()
