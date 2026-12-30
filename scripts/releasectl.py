#!/usr/bin/env python3
"""Build and select versioned, user-local Luma desktop bundles."""
import argparse
from contextlib import ExitStack, contextmanager
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

if __name__ == '__main__':
    # Launches can run from a byte-for-byte copy of a verification revision.
    sys.dont_write_bytecode = True

from profile_record import write_private_json
from novnc_assets import LOCK as NOVNC_LOCK, verify as verify_novnc_assets
from orca_runtime import ORCA_RUNTIME, default_stock_orca, verify_stock_orca
from release_archive import archive_checksum, export_target, pack, unpack, verify_archive
from release_deb import LAUNCHER_VERSION, SYSTEM_ROOT, bundle_deb, launcher_deb, system_slot
from stock_ime_runtime import bundle_metadata as stock_ime_metadata
from stock_ime_runtime import default_runtime as default_ime_runtime
from terminal_session import VTE_RUNTIME, default_terminal_backend, verify_vte_terminal, vte_command

ROOT = Path(__file__).resolve().parents[1]
BUNDLE_SCHEMA = 'luma.desktop-bundle.v1'
SELECTION_SCHEMA = 'luma.desktop-selection.v1'
ARCHIVE_RECEIPT_SCHEMA = 'luma.archive-receipt.v1'
REQUIRED_RUNTIME = ('venv', 'sysroot', 'qt-wayland', 'preview-runtimes',
                    'portal-runtimes', 'portal-builds', 'portal-sandboxes')
OPTIONAL_RUNTIME = ('compat', 'xwayland', 'xwayland-sysroot', 'terminal', 'terminal-ime',
                    'document-ocr', 'document-ocr-runtimes')
TERMINAL_PACKAGES = 'dependencies/terminal-packages.sha256'
PORTAL_BASE_LOCK = 'dependencies/portal/frontend.json'
PORTAL_UPSTREAM_LOCK = 'dependencies/portal/modern-source.json'
RELEASE_PORTAL_ENV = 'LUMA_RELEASE_PORTAL_VERSION'
BUILD_CACHE = ('cargo', 'rustup', 'downloads')
QT_RUNTIME_ENV = 'LUMA_QT_RUNTIME_PREFIX'
PYTHON_EXCLUSIONS = 'dependencies/desktop-python-exclusions.txt'
MANIFEST = 'bundle.json'
REMOTE_PACKAGES = 'dependencies/remote-packages.sha256'
VIDEO_PACKAGES = 'dependencies/webrtc-packages.sha256'
CHROMIUM_LOCK = 'dependencies/chromium/runtime-lock.json'
CHROMIUM_RUNTIME = '.local/chromium'
GTK3_BOOTSTRAP = 'scripts/bootstrap-gtk3.sh'
STAGE_PREFIX = '.build-stage-'
STAGE_LEASE = b'luma.release-stage.v1\n'
INSTALL_PREFIX = '.install-'
INSTALL_LEASE = b'luma.release-install.v1\n'
REMOVE_PREFIX = '.retired-release-'
REMOVE_LEASE = b'luma.release-remove.v1\n'
CANDIDATE_NAME = re.compile(r'candidate-([0-9a-f]{7,54})')
LINK_UNAVAILABLE = (errno.EXDEV, errno.EMLINK, errno.EOPNOTSUPP, errno.EPERM, errno.EACCES, errno.EROFS)


def stage_identity(info):
    return f'{info.st_dev}:{info.st_ino}\n'.encode()


def remove_worktree(directory):
    if os.path.lexists(directory):
        # Sealing removes write access from directories. Only change modes
        # within this private staging payload, without following any links.
        for root, _, _ in os.walk(directory, followlinks=False):
            path = Path(root)
            if path.is_symlink():
                raise ValueError(f'Staging payload is a symlink: {path}')
            path.chmod(stat.S_IMODE(path.stat().st_mode) | 0o700, follow_symlinks=False)
        shutil.rmtree(directory)


class BundleCancelled(Exception):
    def __init__(self, signum):
        self.signum = signum


class BundleWork:
    def __init__(self):
        self.signum = None
        self.waiting = False
        self.published = False
        self.isolate_commands = False
        self.lease_fd = None

    @property
    def pass_fds(self):
        return () if self.lease_fd is None else (self.lease_fd,)

    def check(self):
        if self.signum is not None and not self.published:
            raise BundleCancelled(self.signum)

    def interrupt(self, signum, _frame):
        if self.signum is None:
            self.signum = signum
            if not self.waiting:
                self.check()

    @contextmanager
    def signals(self):
        with ExitStack() as stack:
            stack.callback(setattr, self, 'isolate_commands', self.isolate_commands)
            self.isolate_commands = True
            for signum in (signal.SIGINT, signal.SIGTERM):
                stack.callback(signal.signal, signum, signal.getsignal(signum))
                signal.signal(signum, self.interrupt)
            yield

    @contextmanager
    def defer_interrupt(self):
        # Let an active command or filesystem transaction finish before
        # cleaning paths it can still be using.
        was_waiting = self.waiting
        self.waiting = True
        try:
            yield
        finally:
            self.waiting = was_waiting
            if not was_waiting:
                self.check()

    def run(self, args, **options):
        with self.defer_interrupt():
            return subprocess.run(args, start_new_session=self.isolate_commands,
                                  pass_fds=self.pass_fds, **options)

    def output(self, args, **options):
        return self.run(args, check=True, stdout=subprocess.PIPE, **options).stdout

    @contextmanager
    def directory(self, parent, prefix, lease_header):
        directory = None
        marker = None
        try:
            with self.defer_interrupt():
                directory = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
                marker = directory.with_suffix('.lease')
                self.lease_fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
                fcntl.flock(self.lease_fd, fcntl.LOCK_EX)
                with os.fdopen(self.lease_fd, 'wb', closefd=False) as lease:
                    lease.write(lease_header + stage_identity(directory.lstat()))
            yield directory
        finally:
            if directory is not None:
                with self.defer_interrupt():
                    try:
                        remove_worktree(directory)
                        # Keep the marker until the payload is gone so a
                        # second interrupted cleanup can retry.
                        if self.lease_fd is not None:
                            marker.unlink()
                    finally:
                        if self.lease_fd is not None:
                            os.close(self.lease_fd)
                            self.lease_fd = None

    def recover(self, parent, prefix, lease_header):
        for marker in sorted(parent.glob(f'{prefix}*.lease')):
            try:
                fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
            except OSError:
                continue
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                    continue
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    # A subprocess still holds the same open file description.
                    continue
                record = os.read(fd, 128)
                identity = record.removeprefix(lease_header)
                if identity == record or not re.fullmatch(rb'[0-9]+:[0-9]+\n', identity):
                    continue
                directory = marker.with_suffix('')
                if os.path.lexists(directory):
                    info = directory.lstat()
                    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                            or info.st_mode & 0o022 or stage_identity(info) != identity):
                        continue
                with self.defer_interrupt():
                    remove_worktree(directory)
                    marker.unlink()
            finally:
                os.close(fd)


def version_name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}', value):
        raise ValueError(f'Invalid bundle name: {value!r}')
    return value


def release_reference(value):
    if isinstance(value, str) and value.startswith('system:'):
        name = value.removeprefix('system:')
        if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,63}-[0-9a-f]{24}', name):
            raise ValueError(f'Invalid system bundle reference: {value!r}')
        return value
    return version_name(value)


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def bundle_lock(directory, mode):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, mode)
        yield fd
    finally:
        os.close(fd)


def same_bundle(identity, current):
    return os.path.samestat(identity, current) and identity.st_ctime_ns == current.st_ctime_ns


def running_bundles(versions):
    """Recognize already running sessions from launchers predating bundle locks."""
    active = set()
    user = os.getuid()
    for process in Path('/proc').iterdir():
        if not process.name.isdecimal():
            continue
        try:
            if process.stat().st_uid != user:
                continue
        except OSError:
            continue
        for entry in ('cwd', 'exe'):
            try:
                path = Path(os.readlink(process/entry))
                if path != versions and path.is_relative_to(versions):
                    active.add(path.relative_to(versions).parts[0])
            except OSError:
                continue
    return active


def manifest_digest(manifest):
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def resolve_revision(revision, work):
    return work.output(
        ['git', 'rev-parse', '--verify', '--end-of-options', f'{revision}^{{commit}}'],
        cwd=ROOT, text=True).strip()


def archive_revision(commit, destination, work):
    # Keep the written verification guides with the runtime. Their machine
    # reports and evidence archives can be retrieved from the recorded commit.
    paths = ['.', *(f':(exclude,glob)docs/verification/**/*.{suffix}'
                    for suffix in ('json', 'jsonl', 'gz', 'xz'))]
    with work.defer_interrupt(), subprocess.Popen(
            ['git', 'archive', '--format=tar', commit, '--', *paths], cwd=ROOT, stdout=subprocess.PIPE,
            start_new_session=work.isolate_commands, pass_fds=work.pass_fds) as git:
        with tarfile.open(fileobj=git.stdout, mode='r|') as archive:
            for member in archive:
                path = Path(member.name)
                if path.is_absolute() or '..' in path.parts or path.parts[0] in ('.local', 'target', MANIFEST):
                    raise ValueError(f'Unexpected path in the Git archive: {member.name}')
                if not (member.isdir() or member.isfile()):
                    raise ValueError(f'Unsupported Git archive member: {member.name}')
                archive.extract(member, destination, set_attrs=False)
                (destination/path).chmod(0o755 if member.mode & 0o111 else 0o644)
        # Tar iteration stops at its end marker. Git can still be writing
        # enough record padding to fill the pipe while we wait for it.
        while git.stdout.read(tarfile.RECORDSIZE):
            pass
        if git.wait() != 0:
            raise RuntimeError('Could not archive the selected revision')


def bundle_environment():
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    if producer := env.pop('LUMA_ENV_ROOT', None):
        # The bundle loads its own env.sh. Drop the previous root's injected
        # paths before that happens so Cargo sees a stable, bundle-local sysroot.
        local = Path(producer)/'.local'
        sysroot = local/'sysroot'
        library = sysroot/'usr/lib/x86_64-linux-gnu'
        injected = {
            'PATH': {str(local/name/'bin') for name in ('cargo', 'venv', 'terminal')},
            'CARGO_HOME': {str(local/'cargo')},
            'RUSTUP_HOME': {str(local/'rustup')},
            'PKG_CONFIG_PATH': {str(library/'pkgconfig')},
            'PKG_CONFIG_SYSROOT_DIR': {str(sysroot)},
            'LIBRARY_PATH': {str(library)},
            'LD_LIBRARY_PATH': {str(library)},
        }
        for key, paths in injected.items():
            if key in env:
                remaining = [item for item in env[key].split(os.pathsep) if item not in paths]
                if remaining:
                    env[key] = os.pathsep.join(remaining)
                else:
                    env.pop(key)
    env.pop(QT_RUNTIME_ENV, None)
    env.pop(RELEASE_PORTAL_ENV, None)
    return env


def prepare_fcitx_addon(candidate, runtime, addon, work):
    checker = candidate/f'scripts/fcitx_{addon}_runtime.py'
    if not checker.is_file():
        return
    runtime_name = f'fcitx-{addon}'
    command = ['/usr/bin/python3', '-EBs', str(checker)]
    env = bundle_environment()
    directory = Path(work.output(command, cwd=candidate, env=env, text=True).strip())
    if directory.parent != candidate/'.local'/runtime_name or not re.fullmatch(r'[0-9a-f]{64}', directory.name):
        raise ValueError(f'Invalid Fcitx {addon} build directory in the selected revision')
    source = runtime/runtime_name/directory.name
    if source.is_dir() or (addon == 'gtk4' and source.parent.is_dir()):
        shutil.copytree(source, directory)
    elif addon == 'classicui':
        wayland_repeat_patch = candidate/'dependencies/fcitx5/0002-defer-overdue-first-repeat.patch'
        if not ((candidate/'.local/compat').is_dir() or wayland_repeat_patch.is_file()):
            return
        caches = ('gtk3-downloads', 'fcitx-gtk4-downloads', 'fcitx-classicui-downloads')
        with ExitStack() as cache_links:
            for name in caches:
                (runtime/name).mkdir(parents=True, exist_ok=True)
                link = candidate/'.local'/name
                link.symlink_to(runtime/name, target_is_directory=True)
                cache_links.callback(link.unlink)
            work.run(['bash', 'scripts/bootstrap-fcitx-classicui.sh'], cwd=candidate,
                     env=env, check=True, stdout=sys.stderr)
    else:
        return
    work.run([*command, '--check'], cwd=candidate, env=env, check=True, stdout=subprocess.DEVNULL)


def prepare_gtk3(candidate, work):
    if not (candidate/GTK3_BOOTSTRAP).is_file():
        return None
    checker = candidate/'scripts/gtk3_runtime.py'
    command = ['/usr/bin/python3', '-EBs', str(checker)]
    env = bundle_environment()
    output = work.output(command, cwd=candidate, env=env, text=True)
    directory = Path(output.strip())
    if directory.parent != candidate/'.local/gtk3-builds' or not re.fullmatch(r'[0-9a-f]{64}', directory.name):
        raise ValueError('Invalid GTK3 build directory in the selected revision')
    source = ROOT/'.local/gtk3-builds'/directory.name
    if os.path.lexists(source):
        shutil.copytree(source, directory, symlinks=True)
    else:
        # Build the archived revision using the producer's checksum-pinned downloads.
        cache = ROOT/'.local/gtk3-downloads'
        cache.mkdir(parents=True, exist_ok=True)
        downloads = candidate/'.local/gtk3-downloads'
        downloads.symlink_to(cache, target_is_directory=True)
        try:
            work.run(['bash', GTK3_BOOTSTRAP], cwd=candidate,
                     env=env, check=True, stdout=sys.stderr)
        finally:
            downloads.unlink()
    if not (directory/'COPYING').is_file():
        raise ValueError('The GTK3 runtime is missing its license')
    checked = json.loads(work.output([*command, '--check'], cwd=candidate, env=env, text=True))
    return dict(build=directory.name, libraries=checked['libraries'])


def python_runtime_ignore(source, exclusions, python_cache):
    packages = set()
    if exclusions.is_file():
        for line in exclusions.read_text().splitlines():
            package = line.partition('#')[0].strip()
            if package:
                if not re.fullmatch(r'[a-z0-9]+(?:[-_][a-z0-9]+)*', package):
                    raise ValueError(f'Invalid desktop Python exclusion: {package}')
                packages.add(package)
    modules = {package.replace('-', '_') for package in packages}
    # Never import an installed copy or editable checkout from the producer,
    # including when staging a revision that predates the application package.
    application_files = ('luma', 'luma_desktop-*.dist-info', 'luma_desktop-*.egg-info',
                         '__editable__.luma_desktop-*.pth', '__editable___luma_desktop_*_finder.py')
    package_files = shutil.ignore_patterns(*application_files, *(
        pattern for module in modules for pattern in (
            module, f'{module}.py', f'{module}.libs', f'{module}-*.dist-info', f'{module}-*.egg-info',
        )
    ))

    def ignore(directory, names):
        ignored = python_cache(directory, names)
        path = Path(directory).relative_to(source)
        if path.parts == ('bin',):
            ignored.update(packages.intersection(names))
        elif len(path.parts) == 3 and path.match('lib*/python*/site-packages'):
            ignored.update(package_files(directory, names))
        return ignored

    return ignore


def prepare_runtime(candidate, work, *, stock_terminal=False, stock_ime=False, upstream_portal_version=None):
    local = candidate/'.local'
    local.mkdir()
    runtime = ROOT/'.local'
    python_cache = shutil.ignore_patterns('__pycache__', '*.pyc')
    qt_override = os.environ.get(QT_RUNTIME_ENV)
    for name in REQUIRED_RUNTIME + OPTIONAL_RUNTIME:
        if stock_terminal and name in ('terminal', 'terminal-ime'):
            continue
        if upstream_portal_version and name == 'portal-builds':
            # ScreenCast and FUSE share the base Debian libraries and tools.
            # The selected frontend comes from its separately locked runtime.
            pin = hashlib.sha256((candidate/PORTAL_BASE_LOCK).read_bytes()).hexdigest()
            shutil.copytree(runtime/name/pin, local/name/pin, symlinks=True)
            continue
        directory = Path(qt_override).expanduser() if name == 'qt-wayland' and qt_override else runtime/name
        if name in REQUIRED_RUNTIME or directory.is_dir():
            source = directory.resolve(strict=True)
            ignore = python_runtime_ignore(source, candidate/PYTHON_EXCLUSIONS, python_cache) if name == 'venv' else python_cache
            shutil.copytree(source, local/name, symlinks=True, ignore=ignore)
    if (local/'terminal-ime').is_dir():
        try:
            work.run([str(local/'terminal-ime/bin/foot'), '--version'], cwd=candidate,
                     env=bundle_environment(), check=True, stdout=sys.stderr)
        except (OSError, subprocess.CalledProcessError) as error:
            raise ValueError('The packaged foot launcher could not start') from error
    qt = local/'qt-wayland'
    for link in qt.rglob('*'):
        if link.is_symlink() and not link.resolve(strict=True).is_relative_to(qt):
            raise ValueError(f'Qt runtime link leaves the bundled prefix: {link.relative_to(qt)}')
    # Use the archived revision's own Qt lock and wheel before building Rust.
    work.run(['/usr/bin/python3', '-EBs', 'scripts/qt_runtime.py'], cwd=candidate,
             env=bundle_environment(), check=True, stdout=subprocess.DEVNULL)
    if not stock_ime:
        for addon in ('gtk4', 'classicui'):
            prepare_fcitx_addon(candidate, runtime, addon, work)
    font = (runtime/'fonts-current').resolve(strict=True)
    shutil.copytree(font, local/'font-builds'/font.name)
    for name in BUILD_CACHE:
        (local/name).symlink_to((runtime/name).resolve(strict=True), target_is_directory=True)


def prepare_stock_terminal(candidate, work, *, vte=False):
    cache = ROOT/'.local/terminal-debs'
    cache.mkdir(parents=True, exist_ok=True)
    link = candidate/'.local/terminal-debs'
    link.symlink_to(cache, target_is_directory=True)
    try:
        command = 'scripts/bootstrap-vte-terminal.sh' if vte else 'scripts/bootstrap-stock-terminal.sh'
        work.run(['bash', command], cwd=candidate,
                 env=bundle_environment(), check=True, stdout=sys.stderr)
    finally:
        link.unlink()
    if vte:
        metadata = verify_vte_terminal(candidate)
        environment = bundle_environment()
        work.run([*vte_command(environment, candidate), '--help'], cwd=candidate,
                 env=environment, check=True, stdout=subprocess.DEVNULL)
        return metadata
    return dict(package_lock_sha256=hashlib.sha256((candidate/TERMINAL_PACKAGES).read_bytes()).hexdigest())


def prepare_stock_orca(candidate, work):
    cache = ROOT/'.local/orca-debs'
    cache.mkdir(parents=True, exist_ok=True)
    link = candidate/'.local/orca-debs'
    link.symlink_to(cache, target_is_directory=True)
    try:
        work.run(['bash', 'scripts/bootstrap-orca.sh'], cwd=candidate,
                 env=bundle_environment(), check=True, stdout=sys.stderr)
    finally:
        link.unlink()
    return verify_stock_orca(candidate)


def prepare_ime_backports(candidate, work):
    cache = ROOT/'.local/fcitx-backports-debs'
    cache.mkdir(parents=True, exist_ok=True)
    link = candidate/'.local/fcitx-backports-debs'
    link.symlink_to(cache, target_is_directory=True)
    try:
        work.run(['bash', 'scripts/bootstrap-fcitx-backports.sh'], cwd=candidate,
                 env=bundle_environment(), check=True, stdout=sys.stderr)
    finally:
        link.unlink()


def relocate_remote_audio(remote):
    # The private daemon and its clients use session-specific configuration.
    # Keep the ALSA file inside the bundle and leave host service wiring out.
    alsa = remote/'etc/alsa/conf.d/99-pulse.conf'
    alsa_target = Path('/usr/share/alsa/alsa.conf.d/pulse.conf')
    if alsa.is_symlink() and alsa.readlink() == alsa_target:
        bundled = remote/alsa_target.relative_to('/')
        if not bundled.is_file():
            raise ValueError('Bundled PulseAudio ALSA configuration is missing')
        alsa.unlink()
        alsa.symlink_to(os.path.relpath(bundled, alsa.parent))

    for path, host in (
        ('lib/systemd/system/pulseaudio-enable-autospawn.service', '/dev/null'),
        ('etc/pulse/client.conf.d/01-enable-autospawn.conf', '/run/pulseaudio-enable-autospawn'),
    ):
        link = remote/path
        if link.is_symlink() and link.readlink() == Path(host):
            link.unlink()


def prepare_remote(candidate, work, source):
    depot = ROOT/'.local/remote-debs'
    remote = candidate/'.local/remote'
    remote.mkdir()
    with tempfile.TemporaryDirectory(prefix='.remote-packages-', dir=candidate) as temporary:
        for row in (candidate/REMOTE_PACKAGES).read_text().splitlines():
            checksum, name = row.split()
            if Path(name).name != name or not re.fullmatch(r'[0-9a-f]{64}', checksum):
                raise ValueError('Invalid remote package lock entry')
            package = Path(temporary)/name
            shutil.copyfile(depot/name, package)
            with package.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != checksum:
                    raise ValueError(f'Remote package differs from the selected revision lock: {name}')
            if not name.startswith('libvncserver-dev_'):
                work.run(['/usr/bin/dpkg-deb', '-x', str(package), str(remote)], check=True)
    relocate_remote_audio(remote)
    checker = ['/usr/bin/python3', '-EBs', str(candidate/'scripts/remote_exporter.py')]
    if source is None:
        checked = json.loads(work.output([*checker, '--check-stock-capture'], cwd=candidate, text=True))
        manifest = dict(capture='stock', exporter_sha256=checked['binary_sha256'],
                        build_manifest_sha256=checked['build_manifest_sha256'])
        builder = candidate/'scripts/build-headless-capture.py'
        if builder.is_file():
            capture = json.loads(work.output(['/usr/bin/python3', '-EBs', str(builder),
                                              '--depot', str(depot)], cwd=candidate, text=True))
            manifest['headless_capture_sha256'] = capture['binary_sha256']
        if 'novnc_assets' in checked:
            manifest['novnc_assets'] = checked['novnc_assets']
        return manifest

    # Validate the producer before copying, then validate the selected copy
    # against its own revision's dependency lock.
    exporter = candidate/'.local/remote-exporter'
    shutil.copytree(source.directory, exporter, symlinks=True)
    checked = json.loads(work.output([*checker, '--check-build', str(exporter)], cwd=candidate, text=True))
    if (checked['binary_sha256'] != source.binary_sha256
            or checked['build_manifest_sha256'] != source.manifest_sha256):
        raise ValueError('The selected remote exporter changed while staging')
    return dict(exporter_sha256=checked['binary_sha256'], build_manifest_sha256=checked['build_manifest_sha256'])


def prepare_video(candidate, work):
    depot = ROOT/'.local/webrtc/debs'
    lock = (candidate/VIDEO_PACKAGES).read_bytes()
    with tempfile.TemporaryDirectory(prefix='.webrtc-packages-', dir=candidate) as temporary:
        for row in lock.decode().splitlines():
            checksum, name = row.split()
            if (not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.+~%-]*\.deb', name)
                    or not re.fullmatch(r'[0-9a-f]{64}', checksum)):
                raise ValueError('Invalid WebRTC package lock entry')
            shutil.copyfile(depot/name, Path(temporary)/name)
        work.run(['bash', 'scripts/bootstrap-webrtc.sh', '--from-debs', temporary],
                 cwd=candidate, env=bundle_environment(), check=True, stdout=sys.stderr)
    return dict(package_lock_sha256=hashlib.sha256(lock).hexdigest())


def upstream_portal_metadata(directory):
    source = (directory/PORTAL_UPSTREAM_LOCK).read_bytes()
    lock = json.loads(source)
    if lock.get('schema') != 'luma.portal-modern-source.v1' or lock.get('version') != '1.22.1':
        raise ValueError('Unsupported upstream Portal bundle lock')
    checksum = lock['files'].get('libexec/xdg-desktop-portal')
    if not isinstance(checksum, str) or not re.fullmatch(r'[0-9a-f]{64}', checksum):
        raise ValueError('Invalid upstream Portal frontend checksum')
    return dict(version=lock['version'], lock_sha256=hashlib.sha256(source).hexdigest(),
                frontend_sha256=checksum)


def prepare_upstream_portal(candidate, work, version):
    if not (candidate/PORTAL_UPSTREAM_LOCK).is_file():
        raise ValueError('This revision does not support the selected upstream Portal runtime')
    metadata = upstream_portal_metadata(candidate)
    if metadata['version'] != version:
        raise ValueError('The selected revision locks a different upstream Portal runtime')
    relative = Path('.local/portal-upstream-builds')/metadata['lock_sha256']
    source = ROOT/relative
    if source.is_symlink() or not source.is_dir():
        raise ValueError(f'Prepare the selected Portal with python3 scripts/portal_frontend.py --upstream-version {version}')
    shutil.copytree(source, candidate/relative, symlinks=True)
    work.run(['/usr/bin/python3', '-EBs', 'scripts/portal_frontend.py', '--check', '--upstream-version', version],
             cwd=candidate, env=bundle_environment(), check=True, stdout=subprocess.DEVNULL)
    return metadata


def prepare_screencast(candidate, work, upstream_portal_version=None):
    python = ['/usr/bin/python3', '-EBs']
    env = bundle_environment()
    scripts = candidate/'scripts'
    destination = Path(work.output(
        [*python, '-c', 'from screencast_runtime import inputs, location; print(location(inputs()))'],
        cwd=scripts, env=env, text=True).strip())
    if (destination.parent != candidate/'.local/screencast'
            or not re.fullmatch(r'[0-9a-f]{64}', destination.name)):
        raise ValueError('Invalid ScreenCast runtime directory in the selected revision')
    source = ROOT/'.local/screencast'/destination.name
    if not source.is_dir():
        raise ValueError('Prepare the selected revision with python3 scripts/screencast_runtime.py before staging')
    shutil.copytree(source, destination, symlinks=True)
    if any(path.is_symlink() for path in destination.rglob('*')):
        raise ValueError('The ScreenCast runtime must contain only bundled files')
    for checker in ('portal_runtime.py', 'portal_frontend.py', 'screencast_runtime.py'):
        flags = (['--upstream-version', upstream_portal_version]
                 if checker == 'portal_frontend.py' and upstream_portal_version else [])
        work.run([*python, str(scripts/checker), '--check', *flags], cwd=candidate, env=env,
                 check=True, stdout=subprocess.DEVNULL)
    return dict(runtime=destination.name,
                manifest_sha256=hashlib.sha256((destination/'manifest.json').read_bytes()).hexdigest())


def compile_runtime_python(candidate, work, package=None):
    # Compile only first-party code with the interpreter that will run it.
    # Some older revisions shipped fewer application directories.
    roots = ('shell', 'scripts', 'files', 'settings', 'remote', 'continuity', 'screen_text', 'harness')
    modules = [candidate/name for name in roots if (candidate/name).is_dir()]
    if package is not None:
        modules.append(package)
    if not modules:
        raise ValueError('Missing desktop Python sources')
    # Checked hashes allow source validation after the bundle is relocated.
    work.run([str(candidate/'.local/venv/bin/python'), '-IB', '-m', 'compileall', '-q',
              '--invalidation-mode', 'checked-hash', '-s', str(candidate),
              '-x', r'/(?:verify|test)[-_][^/]+\.py$',
              *map(str, modules)],
             cwd=candidate, env=bundle_environment(), check=True, stdout=sys.stderr)


def build(candidate, profile, work, upstream_portal_version=None):
    env = dict(bundle_environment(), CARGO_TARGET_DIR=str(candidate/'target'))
    for name in ('CARGO_BUILD_TARGET', 'RUSTFLAGS', 'CARGO_ENCODED_RUSTFLAGS', 'LUMA_RELEASE_CARGO_CACHE'):
        env.pop(name, None)
    if (candidate/'scripts/build_release_cargo.py').is_file():
        env['LUMA_RELEASE_CARGO_CACHE'] = str(ROOT/'.local/release-cargo')
    if upstream_portal_version:
        env[RELEASE_PORTAL_ENV] = upstream_portal_version
    args = ['--release'] if profile == 'release' else []
    work.run(['bash', 'scripts/build.sh', *args], cwd=candidate, env=env, check=True, stdout=sys.stderr)
    target = candidate/'target'
    binary = target/profile/'luma-compositor'
    binary.rename(candidate/'luma-compositor')
    shutil.rmtree(target)
    binary.parent.mkdir(parents=True)
    (candidate/'luma-compositor').rename(binary)
    local = candidate/'.local'
    helper_cache = local/'native-helper-cache'
    if helper_cache.exists():
        shutil.rmtree(helper_cache)
    for name in BUILD_CACHE:
        (local/name).unlink()
    for name in ('smithay', 'smithay-client-toolkit', 'winit'):
        prepared = local/f'{name}-patched'
        if prepared.is_dir():
            shutil.rmtree(prepared)
        (local/f'bootstrap-{name}.lock').unlink(missing_ok=True)
    font_link = local/'fonts-current'
    selected_font = font_link.resolve(strict=True).relative_to(local)
    font_link.unlink()
    font_link.symlink_to(selected_font, target_is_directory=True)
    compile_applications(candidate, profile, work)


def compile_applications(candidate, profile, work):
    local = candidate/'.local'
    for cache in candidate.rglob('__pycache__'):
        if cache.is_dir() and not cache.is_symlink():
            shutil.rmtree(cache)
    # Install only the archived revision's own application package.
    app_install = candidate/'scripts/desktop_package.py'
    package = None
    if app_install.is_file():
        work.run([str(local/'venv/bin/python'), '-IB', str(app_install)], cwd=candidate,
                 env=bundle_environment(), check=True, stdout=sys.stderr)
        package, = (local/'venv/lib').glob('python*/site-packages/luma')
    # Older revisions lack the staging helper and retain their original layout.
    qml_build = candidate/'scripts/compile_release_qml.py'
    if profile == 'release' and qml_build.is_file():
        work.run([str(local/'venv/bin/python'), '-IB', str(qml_build)], cwd=candidate,
                 env=bundle_environment(), check=True, stdout=sys.stderr)
    compile_runtime_python(candidate, work, package)


def fingerprint(directory, *, seal=False):
    digest = hashlib.sha256()
    count = 0
    dirs = []
    for path in sorted(directory.rglob('*')):
        relative = str(path.relative_to(directory))
        if relative == MANIFEST:
            continue
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            entry = ['link', os.readlink(path)]
        elif stat.S_ISDIR(info.st_mode):
            dirs.append(path)
            entry = ['directory', mode & ~0o222 if seal else mode]
        elif stat.S_ISREG(info.st_mode):
            if seal and mode & 0o222:
                mode &= ~0o222
                path.chmod(mode)
            with path.open('rb') as file:
                entry = ['file', mode, info.st_size, hashlib.file_digest(file, 'sha256').hexdigest()]
                if seal:
                    os.fsync(file.fileno())
        else:
            raise ValueError(f'Unsupported bundle file: {relative}')
        digest.update(json.dumps([relative, entry], ensure_ascii=True).encode() + b'\n')
        count += 1
    if seal:
        for path in reversed(dirs):
            path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o222)
            sync_directory(path)
    return dict(entries=count, sha256=digest.hexdigest())


def reuse_sealed_runtime(candidate, source):
    roots = [name for name in ('.local', 'target')
             if not (candidate/name).is_symlink() and not (source/name).is_symlink()]

    def runtime_paths(directory):
        for name in roots:
            yield from (directory/name).rglob('*')

    reference = {}
    for path in runtime_paths(source):
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and not info.st_mode & 0o222:
            reference[path.relative_to(source)] = (path, info)

    # Build has finished. Only substitute byte-identical files just before
    # sealing, so all bootstrap steps still receive their private inputs.
    with tempfile.TemporaryDirectory(dir=candidate) as scratch, ExitStack() as permissions:
        replacement = Path(scratch)/'link'
        writable = set()
        for path in runtime_paths(candidate):
            match = reference.get(path.relative_to(candidate))
            if match is None:
                continue
            original, original_info = match
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_dev != original_info.st_dev
                    or info.st_ino == original_info.st_ino or info.st_size != original_info.st_size
                    or info.st_uid != original_info.st_uid or info.st_gid != original_info.st_gid
                    or (info.st_mode & ~0o222) != original_info.st_mode):
                continue
            with path.open('rb') as current, original.open('rb') as previous_file:
                current_sha = hashlib.file_digest(current, 'sha256').digest()
                if current_sha != hashlib.file_digest(previous_file, 'sha256').digest():
                    continue
            try:
                os.link(original, replacement, follow_symlinks=False)
                if path.parent not in writable:
                    mode = stat.S_IMODE(path.parent.lstat().st_mode)
                    if not mode & stat.S_IWUSR:
                        path.parent.chmod(mode | stat.S_IWUSR, follow_symlinks=False)
                        permissions.callback(path.parent.chmod, mode, follow_symlinks=False)
                    writable.add(path.parent)
                replacement.replace(path)
            except OSError as error:
                if error.errno not in LINK_UNAVAILABLE:
                    raise
            finally:
                replacement.unlink(missing_ok=True)


class Releases:
    def __init__(self, store, system_root=SYSTEM_ROOT):
        store = store.expanduser().absolute()
        store.mkdir(mode=0o700, parents=True, exist_ok=True)
        for directory in (store, store/'versions'):
            directory.mkdir(mode=0o700, exist_ok=True)
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError('Use a user-owned bundle store without group or public write access')
        self.store = store.resolve(strict=True)
        self.versions = self.store/'versions'
        self.selection = self.store/'selection.json'
        self.system_versions = system_root.expanduser().resolve()/'versions'

    @contextmanager
    def locked(self, lock_file='.lock'):
        fd = os.open(self.store/lock_file, os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, 'wb') as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            yield

    def state(self):
        try:
            value = json.loads(self.selection.read_text())
        except FileNotFoundError:
            return dict(schema=SELECTION_SCHEMA, active=None, previous=None)
        if not isinstance(value, dict) or set(value) != {'schema', 'active', 'previous'} or value['schema'] != SELECTION_SCHEMA:
            raise ValueError('Invalid bundle selection record')
        for name in ('active', 'previous'):
            if value[name] is not None:
                release_reference(value[name])
        return value

    def _reuse_local_runtime(self, candidate, work):
        device = candidate.stat().st_dev
        recent = []
        for directory in self.versions.iterdir():
            try:
                name = version_name(directory.name)
                info = directory.lstat()
            except (OSError, ValueError):
                continue
            if stat.S_ISDIR(info.st_mode) and info.st_dev == device:
                recent.append((info.st_mtime_ns, name))
        for _, name in sorted(recent, reverse=True):
            work.check()
            with ExitStack() as reader:
                try:
                    directory, _, _ = reader.enter_context(self._inspect_bundle(name))
                except (OSError, ValueError):
                    continue
                reuse_sealed_runtime(candidate, directory)
                return

    def stage(self, name, revision, profile, *, with_remote=False, with_remote_video=False,
              with_screen_cast=False, without_gtk3=False,
              remote_exporter_build=None, with_stock_capture=False, with_stock_terminal=False, with_vte_terminal=False,
              with_stock_ime=False, with_ime_backports=False, with_orca=None, upstream_portal_version=None, work=None):
        from portal_frontend import default_version as default_portal_version

        if with_remote_video and not with_remote:
            raise ValueError('--with-remote-video requires --with-remote')
        if with_stock_capture and (not with_remote or remote_exporter_build is not None):
            raise ValueError('--with-stock-capture requires --with-remote with the Debian capture runtime')
        if with_stock_ime and with_ime_backports:
            raise ValueError('Select one Debian Fcitx runtime')
        if with_stock_terminal and with_vte_terminal:
            raise ValueError('Select one terminal runtime')
        requested_terminal = 'vte' if with_vte_terminal else 'foot' if with_stock_terminal else None
        requested_ime = 'backports' if with_ime_backports else 'system' if with_stock_ime else None
        exporter = None
        if remote_exporter_build is not None:
            if not with_remote:
                raise ValueError('--remote-exporter-build requires --with-remote')
            from remote_exporter import ExporterBuild

            exporter = ExporterBuild(remote_exporter_build)
        work = work if work is not None else BundleWork()
        target = self.versions/name
        commit = resolve_revision(revision, work)

        def reuse():
            directory, manifest = self.validate(name)
            include_orca = default_stock_orca(directory) if with_orca is None else with_orca
            terminal_backend = requested_terminal or default_terminal_backend(directory)
            ime_runtime = requested_ime or default_ime_runtime(directory)
            portal_version = upstream_portal_version or default_portal_version(directory)
            with_gtk3 = not without_gtk3 and (directory/GTK3_BOOTSTRAP).is_file()
            remote = manifest.get('remote', {})
            if (manifest['commit'] != commit or manifest['profile'] != profile
                    or ('remote' in manifest) != with_remote
                    or not isinstance(remote, dict) or ('video' in remote) != with_remote_video
                    or ((with_stock_capture or exporter is not None)
                        and (remote.get('capture') == 'stock') != with_stock_capture)
                    or ('screencast' in manifest) != with_screen_cast
                    or manifest.get('portal', {}).get('version') != portal_version
                    or ('terminal' in manifest) != bool(terminal_backend)
                    or (manifest.get('terminal', {}).get('backend') == 'vte') != (terminal_backend == 'vte')
                    or ('orca' in manifest) != include_orca
                    or manifest.get('ime', {}).get('runtime') != ime_runtime
                    or 'chromium' in manifest
                    or ('gtk3' in manifest) != with_gtk3):
                raise FileExistsError(f'Bundle already exists with a different revision or configuration: {name}')
            if exporter is not None and (
                    remote.get('exporter_sha256') != exporter.binary_sha256
                    or remote.get('build_manifest_sha256') != exporter.manifest_sha256):
                raise FileExistsError(f'Bundle already exists with a different exporter build: {name}')
            if prefix := os.environ.get(QT_RUNTIME_ENV):
                requested = Path(prefix).expanduser()/'build.json'
                bundled = directory/'.local/qt-wayland/build.json'
                if not requested.is_file() or requested.read_bytes() != bundled.read_bytes():
                    raise FileExistsError(f'Bundle already exists with a different Qt runtime: {name}')
            return manifest

        # A concurrent retry shares the sealed result without repeating the build.
        # Keep activation and launch independent of the build duration.
        with self.locked('.stage.lock'):
            work.recover(self.versions, STAGE_PREFIX, STAGE_LEASE)
            if os.path.lexists(target):
                return reuse()
            with work.directory(self.versions, STAGE_PREFIX, STAGE_LEASE) as candidate:
                archive_revision(commit, candidate, work)
                include_orca = default_stock_orca(candidate) if with_orca is None else with_orca
                terminal_backend = requested_terminal or default_terminal_backend(candidate)
                ime_runtime = requested_ime or default_ime_runtime(candidate)
                portal_version = upstream_portal_version or default_portal_version(candidate)
                if ime_runtime and not (candidate/'scripts/stock_ime_runtime.py').is_file():
                    raise ValueError('This revision does not support the original Debian Fcitx runtime')
                if ime_runtime == 'backports' and not (candidate/'scripts/bootstrap-fcitx-backports.sh').is_file():
                    raise ValueError('This revision does not support Debian Backports Fcitx')
                if portal_version and not (candidate/PORTAL_UPSTREAM_LOCK).is_file():
                    raise ValueError('This revision does not support an upstream Portal bundle')
                if terminal_backend == 'vte' and not (candidate/'scripts/bootstrap-vte-terminal.sh').is_file():
                    raise ValueError('This revision does not support the Debian VTE runtime')
                if include_orca and not (candidate/'scripts/bootstrap-orca.sh').is_file():
                    raise ValueError('This revision does not support the bundled Debian Orca runtime')
                prepare_runtime(candidate, work, stock_terminal=bool(terminal_backend), stock_ime=bool(ime_runtime),
                                upstream_portal_version=portal_version)
                if ime_runtime == 'backports':
                    prepare_ime_backports(candidate, work)
                ime = stock_ime_metadata(candidate, runtime=ime_runtime) if ime_runtime else None
                terminal = (prepare_stock_terminal(candidate, work, vte=terminal_backend == 'vte')
                            if terminal_backend else None)
                orca = prepare_stock_orca(candidate, work) if include_orca else None
                gtk3 = None if without_gtk3 else prepare_gtk3(candidate, work)
                remote = prepare_remote(candidate, work, exporter) if with_remote else None
                if with_remote_video:
                    remote['video'] = prepare_video(candidate, work)
                portal = prepare_upstream_portal(candidate, work, portal_version) if portal_version else None
                screencast = prepare_screencast(candidate, work, portal_version) if with_screen_cast else None
                build(candidate, profile, work, portal_version)
                if os.path.lexists(candidate/CHROMIUM_RUNTIME):
                    raise ValueError('New desktop bundles use the system browser')
                self._reuse_local_runtime(candidate, work)
                payload = fingerprint(candidate, seal=True)
                manifest = dict(schema=BUNDLE_SCHEMA, name=name, commit=commit, profile=profile, payload=payload)
                if gtk3 is not None:
                    manifest['gtk3'] = gtk3
                if terminal is not None:
                    manifest['terminal'] = terminal
                if ime is not None:
                    manifest['ime'] = ime
                if orca is not None:
                    manifest['orca'] = orca
                if remote is not None:
                    manifest['remote'] = remote
                if screencast is not None:
                    manifest['screencast'] = screencast
                if portal is not None:
                    manifest['portal'] = portal
                with (candidate/MANIFEST).open('x') as file:
                    json.dump(manifest, file, indent=2)
                    file.write('\n')
                    file.flush()
                    os.fchmod(file.fileno(), 0o444)
                    os.fsync(file.fileno())
                try:
                    with work.defer_interrupt():
                        self.publish(candidate, name, before_rename=work.check)
                        work.published = True
                except FileExistsError:
                    # An install can publish while this build is running.
                    return reuse()
            return manifest

    def publish(self, candidate, name, *, before_rename=None):
        target = self.versions/name
        candidate.chmod(0o555)
        sync_directory(candidate)
        with self.locked():
            if os.path.lexists(target):
                raise FileExistsError(f'Bundle already exists: {name}')
            if before_rename is not None:
                before_rename()
            candidate.rename(target)
            sync_directory(self.versions)

    def validate_directory(self, directory, name=None, *, seal=False):
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError(f'Bundle directory is missing or invalid: {name}')
        path = directory/MANIFEST
        if path.is_symlink() or not path.is_file():
            raise ValueError(f'Invalid bundle manifest: {name}')
        manifest = json.loads(path.read_text())
        if (not isinstance(manifest, dict) or manifest.get('schema') != BUNDLE_SCHEMA
                or (name is not None and manifest.get('name') != name)
                or manifest.get('profile') not in ('debug', 'release')
                or not isinstance(manifest.get('commit'), str)
                or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', manifest['commit'])
                or manifest.get('payload') != fingerprint(directory, seal=seal)):
            raise ValueError(f'Bundle files or manifest changed: {name}')
        version_name(manifest.get('name'))
        executable = directory/'target'/manifest['profile']/'luma-compositor'
        if executable.is_symlink() or not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError(f'Bundle is missing its selected compositor: {name}')
        chromium = directory/CHROMIUM_RUNTIME
        if ('chromium' in manifest) != chromium.is_dir():
            raise ValueError(f'Invalid bundled Chromium declaration: {name}')
        if 'chromium' in manifest:
            browser = chromium/'chrome'
            if (chromium.is_symlink() or browser.is_symlink() or not browser.is_file()
                    or not os.access(browser, os.X_OK)
                    or manifest['chromium'] != json.loads((directory/CHROMIUM_LOCK).read_text())):
                raise ValueError(f'Invalid bundled Chromium runtime: {name}')
        terminal = manifest.get('terminal', {})
        if not isinstance(terminal, dict):
            raise ValueError(f'Invalid terminal declaration: {name}')
        vte = terminal.get('backend') == 'vte'
        if os.path.lexists(directory/VTE_RUNTIME) != vte:
            raise ValueError(f'Invalid bundled VTE declaration: {name}')
        if vte:
            if (terminal != verify_vte_terminal(directory) or os.path.lexists(directory/'.local/terminal')
                    or os.path.lexists(directory/'.local/terminal-ime')):
                raise ValueError(f'Invalid bundled Debian VTE runtime: {name}')
        elif 'terminal' in manifest:
            foot = directory/'.local/terminal/usr/bin/foot'
            wrapper = directory/'.local/terminal/bin/foot'
            package_lock = directory/TERMINAL_PACKAGES
            if (os.path.lexists(directory/'.local/terminal-ime') or not package_lock.is_file()
                    or any(path.is_symlink() or not path.is_file() or not os.access(path, os.X_OK)
                           for path in (foot, wrapper))
                    or manifest['terminal'] != {
                        'package_lock_sha256': hashlib.sha256(package_lock.read_bytes()).hexdigest(),
                    }):
                raise ValueError(f'Invalid bundled Debian Foot runtime: {name}')
        if os.path.lexists(directory/ORCA_RUNTIME) != ('orca' in manifest):
            raise ValueError(f'Invalid bundled Orca declaration: {name}')
        if 'orca' in manifest and manifest['orca'] != verify_stock_orca(directory):
            raise ValueError(f'Invalid bundled Debian Orca runtime: {name}')
        if 'ime' in manifest:
            ime = manifest['ime']
            if (not isinstance(ime, dict) or ime.get('runtime') not in ('system', 'backports')
                    or ime != stock_ime_metadata(directory, runtime=ime['runtime'])
                    or any(os.path.lexists(directory/'.local'/module) for module in ('fcitx-classicui', 'fcitx-gtk4'))):
                raise ValueError(f'Invalid bundled Debian Fcitx runtime: {name}')
        remote = manifest.get('remote', {})
        if not isinstance(remote, dict):
            raise ValueError(f'Invalid remote bundle declaration: {name}')
        if remote.get('capture') in ('stock', 'headless') and ((directory/NOVNC_LOCK).is_file() or 'novnc_assets' in remote):
            if remote.get('novnc_assets') != verify_novnc_assets(directory):
                raise ValueError(f'Invalid bundled Debian noVNC runtime: {name}')
        adapter = directory/'.local/remote/headless-capture'
        if os.path.lexists(adapter) != ('headless_capture_sha256' in remote):
            raise ValueError(f'Invalid headless capture declaration: {name}')
        if 'headless_capture_sha256' in remote and (
                remote.get('capture') not in ('stock', 'headless') or not adapter.is_file() or adapter.is_symlink()
                or not os.access(adapter, os.X_OK)
                or hashlib.sha256(adapter.read_bytes()).hexdigest() != remote['headless_capture_sha256']):
            raise ValueError(f'Invalid headless capture executable: {name}')
        upstream = directory/'.local/portal-upstream-builds'
        if os.path.lexists(upstream) != ('portal' in manifest):
            raise ValueError(f'Invalid bundled upstream Portal declaration: {name}')
        if 'portal' in manifest:
            metadata = upstream_portal_metadata(directory)
            base = directory/'.local/portal-builds'
            base_pin = hashlib.sha256((directory/PORTAL_BASE_LOCK).read_bytes()).hexdigest()
            runtime = upstream/metadata['lock_sha256']
            frontend = runtime/'libexec/xdg-desktop-portal'
            if (manifest['portal'] != metadata or upstream.is_symlink() or not upstream.is_dir()
                    or set(upstream.iterdir()) != {runtime} or runtime.is_symlink()
                    or base.is_symlink() or not base.is_dir() or set(base.iterdir()) != {base/base_pin}
                    or frontend.is_symlink() or not frontend.is_file() or not os.access(frontend, os.X_OK)):
                raise ValueError(f'Invalid bundled upstream Portal runtime: {name}')
            with frontend.open('rb') as source:
                if hashlib.file_digest(source, 'sha256').hexdigest() != metadata['frontend_sha256']:
                    raise ValueError(f'Invalid bundled upstream Portal executable: {name}')
        return manifest

    def bundle_directory(self, name):
        release_reference(name)
        if name.startswith('system:'):
            return self.system_versions/name.removeprefix('system:')
        return self.versions/name

    def validate(self, name):
        directory = self.bundle_directory(name)
        if name.startswith('system:'):
            manifest = self.validate_directory(directory)
            if system_slot(manifest) != directory.name:
                raise ValueError(f'System bundle identity changed: {name}')
            return directory, manifest
        return directory, self.validate_directory(directory, name)

    @contextmanager
    def use_bundle(self, selected):
        # Pin the selected bundle before releasing the store lock. Its read
        # lease protects it from removal while we fingerprint the payload.
        with ExitStack() as reader:
            with self.locked():
                name = selected or self.state()['active']
                if name is None:
                    raise ValueError('Activate a desktop bundle or select one with --bundle')
                directory = self.bundle_directory(name)
                if directory.is_symlink() or not directory.is_dir():
                    raise ValueError(f'Bundle directory is missing or invalid: {name}')
                lease = reader.enter_context(bundle_lock(directory, fcntl.LOCK_SH))
            _, manifest = self.validate(name)
            yield name, directory, manifest, lease

    @contextmanager
    def _inspect_bundle(self, name, *, wait=False):
        directory = self.bundle_directory(name)
        mode = fcntl.LOCK_SH if wait else fcntl.LOCK_SH | fcntl.LOCK_NB
        with bundle_lock(directory, mode) as lease:
            identity = os.fstat(lease)
            if not same_bundle(identity, directory.lstat()):
                raise ValueError(f'Bundle directory changed: {name}')
            _, manifest = self.validate(name)
            yield directory, identity, manifest

    def inventory(self):
        validated = {}
        for directory in sorted(self.versions.iterdir()):
            try:
                name = version_name(directory.name)
            except ValueError:
                continue
            try:
                # Hash only the pinned directory. Other versions and the
                # default selection can be opened while this read is in progress.
                with self._inspect_bundle(name, wait=True) as (_, identity, manifest):
                    validated[name] = (identity, manifest)
            except (OSError, ValueError):
                validated[name] = (None, None)

        with self.locked():
            state = self.state()
            running = running_bundles(self.versions)
            versions = []
            for name, (identity, manifest) in validated.items():
                directory = self.versions/name
                labels = []
                if name == state['active']:
                    labels.append('active')
                if name == state['previous']:
                    labels.append('previous')
                try:
                    current = directory.lstat()
                    if identity is None or not same_bundle(identity, current):
                        raise ValueError(f'Bundle directory changed during inventory: {name}')
                    # A shared lock holder may still be starting and have
                    # no child process referring to the bundle yet.
                    busy = name in running
                    try:
                        with bundle_lock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB):
                            pass
                    except BlockingIOError:
                        busy = True
                    if busy:
                        labels.append('in_use')
                    versions.append(dict(name=name, commit=manifest['commit'], profile=manifest['profile'],
                                         protection=labels, removable=not labels))
                except FileNotFoundError:
                    continue
                except (OSError, ValueError):
                    versions.append(dict(name=name, protection=labels+['invalid'], removable=False))
            return dict(selection=state, versions=versions)

    def _detach_bundle(self, directory):
        # Record the original inode before moving it out of the selectable
        # namespace. Stage and install locks stay held through deletion, and
        # a later removal can finish cleanup after interruption.
        with tempfile.NamedTemporaryFile(prefix=REMOVE_PREFIX, suffix='.lease', dir=self.versions,
                                         delete=False) as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            marker = Path(lease.name)
            retired = marker.with_suffix('')
            lease.write(REMOVE_LEASE + stage_identity(directory.lstat()))
            lease.flush()
            os.fsync(lease.fileno())
            sync_directory(self.versions)
            directory.rename(retired)
            sync_directory(self.versions)
            return retired, marker

    def _cleanup_detached(self, detached):
        for retired, marker in detached:
            remove_worktree(retired)
            marker.unlink()
        if detached:
            sync_directory(self.versions)

    def _check_unselected(self, name):
        selection = self.state()
        if name in (selection['active'], selection['previous']):
            raise ValueError(f'Bundle is selected or retained for rollback: {name}')

    def remove(self, name):
        version_name(name)
        with self.locked('.stage.lock'), self.locked('.install.lock'):
            BundleWork().recover(self.versions, REMOVE_PREFIX, REMOVE_LEASE)
            self._check_unselected(name)
            if not os.path.lexists(self.versions/name):
                return dict(name=name, removed=False)
            try:
                with self._inspect_bundle(name) as (directory, identity, manifest):
                    pass
                with self.locked(), bundle_lock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB) as lease:
                    self._check_unselected(name)
                    if not same_bundle(identity, os.fstat(lease)):
                        raise ValueError(f'Bundle directory changed: {name}')
                    if name in running_bundles(self.versions):
                        raise ValueError(f'Bundle is in use: {name}')
                    detached = self._detach_bundle(directory)
            except BlockingIOError:
                raise ValueError(f'Bundle is in use: {name}') from None
            self._cleanup_detached([detached])
            return dict(name=name, commit=manifest['commit'], removed=True)

    def _prune_plan(self, selection, cutoff, keep):
        eligible, kept = {}, {}
        running = running_bundles(self.versions)
        for directory in sorted(self.versions.iterdir()):
            name = directory.name
            if name.startswith('.'):
                continue
            candidate = CANDIDATE_NAME.fullmatch(name)
            if name == selection['active']:
                kept[name] = 'active'
            elif name == selection['previous']:
                kept[name] = 'previous'
            elif name in keep:
                kept[name] = 'explicit'
            elif not candidate:
                kept[name] = 'named'
            elif selection['active'] is None:
                kept[name] = 'no_active'
            else:
                try:
                    if directory.lstat().st_mtime_ns >= cutoff:
                        kept[name] = 'recent'
                    elif name in running:
                        kept[name] = 'in_use'
                    else:
                        with self._inspect_bundle(name) as (_, identity, manifest):
                            if not manifest['commit'].startswith(candidate[1]):
                                kept[name] = 'invalid'
                            else:
                                eligible[name] = identity
                except BlockingIOError:
                    kept[name] = 'in_use'
                except (OSError, ValueError):
                    kept[name] = 'invalid'
        return eligible, kept

    def prune_candidates(self, older_than_hours, keep, *, apply=False):
        if older_than_hours < 1:
            raise ValueError('Candidate retention must be at least one hour')
        keep = {version_name(name) for name in keep}
        with ExitStack() as locks:
            if apply:
                locks.enter_context(self.locked('.stage.lock'))
                locks.enter_context(self.locked('.install.lock'))
            if apply:
                BundleWork().recover(self.versions, REMOVE_PREFIX, REMOVE_LEASE)
            cutoff = time.time_ns() - older_than_hours * 3_600_000_000_000
            while True:
                selection = self.state()
                eligible, kept = self._prune_plan(selection, cutoff, keep)
                detached = []
                candidates = []
                # Pin the checked default until the selection is rechecked and
                # any available candidates have left the selectable namespace.
                with ExitStack() as active:
                    active_identity = None
                    if eligible:
                        try:
                            active_dir, active_identity, _ = active.enter_context(
                                self._inspect_bundle(selection['active']))
                        except (OSError, ValueError):
                            pass
                    with self.locked():
                        if self.state() != selection:
                            continue
                        if active_identity is not None:
                            try:
                                if not same_bundle(active_identity, active_dir.lstat()):
                                    active_identity = None
                            except OSError:
                                active_identity = None
                        running = running_bundles(self.versions) if eligible else set()
                        for name, identity in eligible.items():
                            directory = self.versions/name
                            with ExitStack() as guard:
                                try:
                                    lease = guard.enter_context(bundle_lock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB))
                                    current = os.fstat(lease)
                                except BlockingIOError:
                                    kept[name] = 'in_use'
                                    continue
                                except OSError:
                                    kept[name] = 'invalid'
                                    continue
                                if not same_bundle(identity, current):
                                    kept[name] = 'invalid'
                                elif current.st_mtime_ns >= cutoff:
                                    kept[name] = 'recent'
                                elif name in running:
                                    kept[name] = 'in_use'
                                elif active_identity is None:
                                    kept[name] = 'invalid_active'
                                else:
                                    if apply:
                                        detached.append(self._detach_bundle(directory))
                                    candidates.append(name)
                self._cleanup_detached(detached)
                return dict(mode='apply' if apply else 'preview', selection=selection,
                            older_than_hours=older_than_hours, candidates=candidates,
                            removed=candidates if apply else [], kept=kept)

    def export(self, name, output, *, work=None):
        work = work if work is not None else BundleWork()
        with self.use_bundle(name) as (_, directory, manifest, _):
            output = output.expanduser().absolute()
            if os.path.lexists(output):
                raise FileExistsError(f'Archive already exists: {output}')
            with export_target(output) as (temporary, source, destination):
                pack(directory, temporary)
                temporary.flush()
                os.fsync(temporary.fileno())
                temporary.seek(0)
                checksum = hashlib.file_digest(temporary, 'sha256').hexdigest()
                with work.defer_interrupt():
                    work.check()
                    # A directory-relative target selects linkat, which can follow
                    # the /proc descriptor link for an unnamed output inode.
                    os.link(source, output.name, dst_dir_fd=destination, follow_symlinks=True)
                    os.fsync(destination)
                    work.published = True
        return dict(name=manifest['name'], archive=str(output), sha256=checksum)

    def install(self, archive, checksum, *, work=None):
        archive_checksum(checksum)
        archive = archive.expanduser()
        work = work if work is not None else BundleWork()
        with self.locked('.install.lock'):
            work.recover(self.versions, INSTALL_PREFIX, INSTALL_LEASE)
            receipts = self.store/'.archive-receipts'
            receipts.mkdir(mode=0o700, exist_ok=True)
            info = receipts.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError('Use a private, user-owned archive receipt directory')

            for receipt in receipts.glob('*.json'):
                try:
                    name = version_name(receipt.stem)
                    info = receipt.lstat()
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                            or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 512):
                        continue
                    record = json.loads(receipt.read_text())
                except (OSError, ValueError):
                    continue
                if (not isinstance(record, dict) or record.get('schema') != ARCHIVE_RECEIPT_SCHEMA
                        or record.get('archive_sha256') != checksum
                        or not os.path.lexists(self.versions/name)):
                    continue
                verify_archive(archive, checksum)
                _, installed = self.validate(name)
                if record.get('manifest_sha256') == manifest_digest(installed):
                    return installed

            with work.directory(self.versions, INSTALL_PREFIX, INSTALL_LEASE) as candidate:
                unpack(archive, checksum, candidate)
                self._reuse_local_runtime(candidate, work)
                manifest = self.validate_directory(candidate, seal=True)
                name = manifest['name']
                try:
                    with work.defer_interrupt():
                        self.publish(candidate, name, before_rename=work.check)
                        work.published = True
                except FileExistsError:
                    _, installed = self.validate(name)
                    if installed != manifest:
                        raise FileExistsError(f'Bundle already exists with different contents: {name}')
                    work.published = True

            fd, temporary = tempfile.mkstemp(prefix='.receipt-', dir=receipts)
            try:
                with os.fdopen(fd, 'w') as output:
                    json.dump(dict(schema=ARCHIVE_RECEIPT_SCHEMA, archive_sha256=checksum,
                                   manifest_sha256=manifest_digest(manifest)), output)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, receipts/f'{name}.json')
                sync_directory(receipts)
            finally:
                Path(temporary).unlink(missing_ok=True)
            return manifest

    def select(self, name):
        with self.locked():
            state = self.state()
            if name is None:
                name = state['previous']
                if name is None:
                    raise ValueError('No previous desktop bundle is selected')
            _, manifest = self.validate(name)
            self._require_system_browser(name, manifest)
            if name == state['active']:
                return state
            state.update(active=name, previous=state['active'])
            write_private_json(self.selection, state)
            return state

    @staticmethod
    def _require_system_browser(name, manifest):
        if 'chromium' in manifest:
            raise ValueError(f'{name} contains a historical Chromium runtime. '
                             'Select a bundle that uses the system browser for desktop launch, '
                             'or use launch --bundle for historical verification.')

    def forget_rollback(self, name):
        release_reference(name)
        with self.locked():
            state = self.state()
            if state['previous'] != name:
                raise ValueError(f'Bundle is not the rollback selection: {name}')
            state['previous'] = None
            write_private_json(self.selection, state)
            return state

    def launch(self, selected, arguments):
        with self.use_bundle(selected) as (name, directory, manifest, lease):
            if not selected:
                self._require_system_browser(name, manifest)
            self.exec_session(name, directory, manifest, lease, arguments)

    def exec_session(self, name, directory, manifest, lease, arguments):
        env = bundle_environment()
        env['LUMA_WEBRTC_RUNTIME'] = str(directory/'.local/webrtc')
        video_requested = any(option.split('=', 1)[0] == '--remote-video-address' for option in arguments)
        if video_requested and 'video' not in manifest.get('remote', {}):
            raise ValueError('Stage this version with --with-remote-video before enabling remote video')
        if '--with-screen-cast' in arguments and 'screencast' not in manifest:
            raise ValueError('Stage this version with --with-screen-cast before enabling screen sharing')
        if manifest.get('terminal', {}).get('backend') == 'vte':
            backend_flags = [
                arg.split('=', 1)[1] if '=' in arg else arguments[index + 1] if index + 1 < len(arguments) else ''
                for index, arg in enumerate(arguments) if arg.split('=', 1)[0] == '--terminal-backend'
            ]
            if any(backend != 'vte' for backend in backend_flags):
                raise ValueError('This bundle contains the VTE terminal runtime')
            if not backend_flags:
                arguments = [*arguments, '--terminal-backend=vte']
        if '--stock-ime' in arguments and 'ime' not in manifest:
            raise ValueError('Stage this version with --with-stock-ime before selecting the Debian IME runtime')
        backports = manifest.get('ime', {}).get('runtime') == 'backports'
        if '--ime-backports' in arguments and not backports:
            raise ValueError('Stage this version with --with-ime-backports before selecting Debian Backports Fcitx')
        if 'ime' in manifest and '--with-ime' in arguments and '--stock-ime' not in arguments:
            arguments = [*arguments, '--stock-ime']
        if backports and '--with-ime' in arguments and '--ime-backports' not in arguments:
            arguments = [*arguments, '--ime-backports']
        direct = '--direct-desktop' in arguments
        if direct or '--with-remote' in arguments:
            if 'remote' not in manifest:
                raise ValueError('Stage this version with --with-remote before launching a remote session')
            if direct or '--headless' in arguments:
                if not manifest['remote'].get('headless_capture_sha256'):
                    raise ValueError('This bundle has no headless RFB exporter')
            elif manifest['remote'].get('capture') == 'headless':
                raise ValueError('This Devbox build supports --direct-desktop or --headless only')
            elif manifest['remote'].get('capture') == 'stock':
                if '--remote-stock-capture' not in arguments:
                    arguments = [*arguments, '--remote-stock-capture']
            else:
                if '--remote-stock-capture' in arguments:
                    raise ValueError('Stage this version with --with-stock-capture before selecting stock capture')
                arguments = [*arguments, '--remote-exporter-build', str(directory/'.local/remote-exporter')]
        if 'gtk3' in manifest and not any(option.split('=', 1)[0]=='--gtk3' for option in arguments):
            arguments = [*arguments, '--gtk3', 'luma']
        if 'chromium' in manifest and not any(option.split('=', 1)[0] == '--chromium-executable'
                                              for option in arguments):
            arguments = [*arguments, '--chromium-executable', str(directory/CHROMIUM_RUNTIME/'chrome')]
        run = self.store/'runs'/f'{name}-{os.getpid()}-{os.urandom(4).hex()}'
        launch = directory/'scripts/run-session.sh'
        # Resolve the selected release once. All children and restarts use
        # the same physical path even when a new release becomes active.
        os.set_inheritable(lease, True)
        os.execve('/usr/bin/bash', ['bash', str(launch), '--output-dir', str(run), *arguments,
                                   '--profile', manifest['profile']], env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--store', type=Path, default=ROOT/'.local/releases')
    parser.add_argument('--system-root', type=Path, default=SYSTEM_ROOT)
    commands = parser.add_subparsers(dest='command', required=True)
    stage = commands.add_parser('stage', help='build or reuse a sealed bundle for the requested Git revision')
    stage.add_argument('name', type=version_name)
    stage.add_argument('--revision', default='HEAD')
    stage.add_argument('--profile', choices=('release', 'debug'), default='release')
    stage.add_argument('--with-remote', action='store_true',
                       help='include the remote gateway, Debian capture tools and noVNC web client. '
                            'Desktop applications use the system browser.')
    stage.add_argument('--with-stock-capture', action='store_true',
                       help='explicitly select the default Debian capture with Luma input')
    terminal = stage.add_mutually_exclusive_group()
    terminal.add_argument('--with-stock-terminal', action='store_true',
                       help='stage the Debian Foot runtime')
    terminal.add_argument('--with-vte-terminal', action='store_true',
                          help='select Debian VTE explicitly for a supported historical revision')
    orca = stage.add_mutually_exclusive_group()
    orca.add_argument('--with-orca', action='store_true', default=None,
                      help='include Debian Orca explicitly for a supported historical revision')
    orca.add_argument('--without-orca', dest='with_orca', action='store_false',
                      help='omit the Debian screen reader runtime from this bundle')
    ime = stage.add_mutually_exclusive_group()
    ime.add_argument('--with-stock-ime', action='store_true',
                     help='use the original Debian Fcitx runtime supplied by the checked host packages')
    ime.add_argument('--with-ime-backports', action='store_true',
                     help='select Debian Backports Fcitx explicitly for a supported historical revision')
    stage.add_argument('--remote-exporter-build', type=Path, metavar='DIR',
                       help='stage a specific checked historical exporter for reproduction')
    stage.add_argument('--with-remote-video', action='store_true', help='include the pinned direct video runtime')
    stage.add_argument('--with-screen-cast', action='store_true', help='include the pinned screen sharing runtime')
    stage.add_argument('--upstream-portal-version', choices=('1.22.1',),
                       help='seal the selected original frontend in place of the historical frontend')
    stage.add_argument('--without-gtk3', action='store_true', help='keep the system GTK3 runtime in this release')
    export = commands.add_parser('export', help='write a checked bundle archive and its SHA-256')
    export.add_argument('name', type=release_reference)
    export.add_argument('archive', type=Path)
    install = commands.add_parser('install', help='verify and install or reuse an archive without activating it')
    install.add_argument('archive', type=Path)
    install.add_argument('--sha256', required=True, help='archive digest obtained from the producer')
    deb = commands.add_parser('deb', help='build a co-installable Debian package for a sealed bundle')
    deb.add_argument('name', type=release_reference)
    deb.add_argument('archive', type=Path)
    deb.add_argument('--version', default=LAUNCHER_VERSION)
    launcher = commands.add_parser('deb-launcher', help='build the shared Debian launcher package')
    launcher.add_argument('archive', type=Path)
    launcher.add_argument('--version', default=LAUNCHER_VERSION)
    activate = commands.add_parser('activate', help='select the bundle for the next desktop launch')
    activate.add_argument('name', type=release_reference)
    commands.add_parser('rollback', help='select the previous complete bundle')
    forget = commands.add_parser('forget-rollback', help='clear the named rollback selection')
    forget.add_argument('name', type=release_reference)
    commands.add_parser('status', help='show the active and previous selections')
    commands.add_parser('list', help='list local versions and their protection from removal')
    remove = commands.add_parser('remove', help='remove one unused local version by name')
    remove.add_argument('name', type=version_name)
    prune = commands.add_parser('prune-candidates', help='preview removal of old, unused Git-named candidates')
    prune.add_argument('--older-than-hours', type=int, default=72)
    prune.add_argument('--keep', type=version_name, action='append', default=[], metavar='NAME')
    prune.add_argument('--apply', action='store_true', help='retire the eligible candidates')
    launch = commands.add_parser('launch', help='launch a bundle with normal session options')
    launch.add_argument('--bundle', type=release_reference)
    launch.add_argument('options', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        releases = Releases(args.store, args.system_root)
        if args.command == 'stage':
            work = BundleWork()
            with work.signals():
                result = releases.stage(args.name, args.revision, args.profile, with_remote=args.with_remote,
                                        with_remote_video=args.with_remote_video,
                                        with_screen_cast=args.with_screen_cast,
                                        without_gtk3=args.without_gtk3,
                                        remote_exporter_build=args.remote_exporter_build,
                                        with_stock_capture=args.with_stock_capture,
                                        with_stock_terminal=args.with_stock_terminal,
                                        with_vte_terminal=args.with_vte_terminal,
                                        with_stock_ime=args.with_stock_ime,
                                        with_ime_backports=args.with_ime_backports,
                                        with_orca=args.with_orca,
                                        upstream_portal_version=args.upstream_portal_version, work=work)
        elif args.command == 'export':
            work = BundleWork()
            with work.signals():
                result = releases.export(args.name, args.archive, work=work)
        elif args.command == 'install':
            work = BundleWork()
            with work.signals():
                result = releases.install(args.archive, args.sha256, work=work)
        elif args.command == 'deb':
            with releases.use_bundle(args.name) as (_, directory, manifest, _):
                result = bundle_deb(directory, manifest, args.archive, args.version, fingerprint=fingerprint)
        elif args.command == 'deb-launcher':
            result = launcher_deb(args.archive, args.version)
        elif args.command == 'status':
            result = releases.state()
        elif args.command == 'list':
            result = releases.inventory()
        elif args.command == 'forget-rollback':
            result = releases.forget_rollback(args.name)
        elif args.command == 'remove':
            result = releases.remove(args.name)
        elif args.command == 'prune-candidates':
            result = releases.prune_candidates(args.older_than_hours, args.keep, apply=args.apply)
        elif args.command == 'launch':
            options = args.options[1:] if args.options[:1] == ['--'] else args.options
            releases.launch(args.bundle, options)
        else:
            result = releases.select(args.name if args.command == 'activate' else None)
        print(json.dumps(result, sort_keys=True))
    except BundleCancelled as error:
        action = {'stage': 'staging', 'install': 'installation', 'export': 'export'}[args.command]
        parser.exit(128 + error.signum, f'Bundle {action} cancelled\n')
    except (OSError, ValueError, RuntimeError, tarfile.TarError, EOFError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
