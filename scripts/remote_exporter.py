"""Validate the opt-in exporter and own the launcher's supervisor connection."""
import hashlib
import json
import os
from pathlib import Path
import select
import socket

from control_client import ControlClient
from novnc_assets import verify as verify_novnc_assets

ROOT = Path(__file__).resolve().parents[1]
DEPENDENCY = ROOT / 'dependencies/remote-exporter'


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def start_ticks(pid):
    return Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1].split()[19]


def mapped_libraries(maps, names):
    """The pathname is the entire sixth field, including spaces and deletion markers."""
    libraries = set()
    for line in maps.splitlines():
        fields = line.split(None, 5)
        if len(fields) == 6 and fields[5].startswith('/'):
            path = Path(fields[5])
            if any(name in path.name for name in names):
                libraries.add(str(path.resolve()))
    return libraries


def default_exporter_build():
    selected = ROOT / '.local/remote-exporter-current'
    return selected if os.path.lexists(selected) else ROOT / '.local/remote-exporter'


def activate_build(directory):
    # Keep historical build directories at their original paths; ELF library
    # paths and old source manifests remain reviewable. Select only a fully
    # checked immutable build, and never replace a user file/directory.
    import secrets
    build = ExporterBuild(directory)
    selected = ROOT / '.local/remote-exporter-current'
    if os.path.lexists(selected) and not selected.is_symlink():
        raise RuntimeError('Refusing to replace a non-symlink exporter selection')
    pending = selected.with_name(selected.name + '-' + secrets.token_hex(8))
    try:
        pending.symlink_to(build.directory)
        os.replace(pending, selected)
    finally:
        if pending.is_symlink():
            pending.unlink()
    if selected.resolve() != build.directory:
        raise RuntimeError('Exporter selection did not resolve to the checked build')
    return dict(selected=str(selected), directory=str(build.directory),
                binary_sha256=build.binary_sha256, build_manifest_sha256=build.manifest_sha256)


class SourceFailure(RuntimeError):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


class ExporterRuntime:
    def _inside(self, name):
        path = (self.directory / name).resolve(strict=True)
        if not path.is_relative_to(self.directory):
            raise RuntimeError('Remote exporter artifact escapes its build directory')
        return path

    def verify_process(self, process, endpoint, source_epoch):
        """Check the executable and VNC libraries actually mapped by our child."""
        try:
            return self._verify_process(process, endpoint, source_epoch)
        except (OSError, ValueError, KeyError, IndexError) as error:
            reason = 'exporter_exited' if process.poll() is not None else 'source_configuration_changed'
            raise SourceFailure(reason, f'Cannot verify the current exporter: {error}') from error

    def _verify_process(self, process, endpoint, source_epoch):
        if process.poll() is not None:
            raise SourceFailure('exporter_exited', 'Remote exporter exited before identity verification')
        ticks = start_ticks(process.pid)
        actual = digest(f'/proc/{process.pid}/exe')
        if actual != self.binary_sha256:
            raise SourceFailure('source_identity_mismatch', 'Running exporter ELF differs from the selected build')
        maps = Path(f'/proc/{process.pid}/maps').read_text()
        loaded = mapped_libraries(maps, ('libvnc',))
        if loaded != set(self.libraries):
            raise SourceFailure('source_identity_mismatch', 'Running exporter loaded unexpected VNC libraries')
        if any(digest(path) != expected for path, expected in self.libraries.items()):
            raise SourceFailure('source_configuration_changed', 'Running exporter VNC libraries changed')
        if digest(self.manifest_path) != self.manifest_sha256:
            raise SourceFailure('source_configuration_changed', 'Remote exporter manifest changed during launch')
        if process.poll() is not None or start_ticks(process.pid) != ticks:
            raise SourceFailure('source_identity_mismatch', 'Remote exporter identity changed during verification')
        stat = endpoint.stat()
        return dict(pid=process.pid, start_ticks=ticks, source_epoch=source_epoch,
                    rfb_socket=str(endpoint), rfb_socket_dev=stat.st_dev, rfb_socket_inode=stat.st_ino,
                    binary=str(self.binary), binary_sha256=actual,
                    build_manifest=str(self.manifest_path), build_manifest_sha256=self.manifest_sha256,
                    source_inputs=self.inputs, loaded_libraries=self.libraries,
                    argv=[str(value) for value in process.args])


class ExporterBuild(ExporterRuntime):
    """Check local build records against this checkout's locked source inputs."""

    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        if not self.directory.is_relative_to((ROOT / '.local').resolve()):
            raise RuntimeError('Remote exporter build must be below this repository .local')
        self.manifest_path = self.directory / 'build.json'
        if not self.manifest_path.is_file():
            raise RuntimeError('Build the controlled exporter with scripts/bootstrap-remote-exporter.sh '
                               'or select an existing build with --remote-exporter-build')
        self.manifest_sha256 = digest(self.manifest_path)
        manifest = json.loads(self.manifest_path.read_text())
        lock = json.loads((DEPENDENCY / 'source.json').read_text())
        if manifest.get('passed') is not True or manifest.get('inputs_unchanged') is not True:
            raise RuntimeError('Remote exporter build did not pass its source checks')
        if [Path(row['file']).name for row in lock['patches']] != [
                '0001-private-terminal-fence-prototype.patch',
                '0002-initialize-unix-peer-address-length.patch',
                '0003-modifier-owner-reset.patch',
                '0004-preserve-explicit-shift-tab.patch',
                '0005-forward-horizontal-wheel-buttons.patch',
                '0006-preserve-function-key-modifiers.patch',
                '0007-fast-updates-after-pointer-click.patch',
                '0008-clear-standard-locks-before-terminal.patch',
                '0009-opt-in-continuous-framebuffer-updates.patch']:
            raise RuntimeError('Remote exporter requires the complete locked patch set')
        inputs = [DEPENDENCY / 'source.json', DEPENDENCY / 'build.py',
                  ROOT / 'scripts/bootstrap-remote-exporter.sh']
        for patch in lock['patches']:
            path = (DEPENDENCY / patch['file']).resolve()
            if not path.is_relative_to(DEPENDENCY) or path.stat().st_size != patch['size'] or digest(path) != patch['sha256']:
                raise RuntimeError('Remote exporter patch differs from its source lock')
            inputs.append(path)
        expected_inputs = {str(path.relative_to(ROOT)): digest(path) for path in inputs}
        if manifest.get('inputs') != expected_inputs:
            raise RuntimeError('Remote exporter build inputs differ from this checkout; build a new output directory')
        required_sources = {'src/x11vnc/config.h', 'sysroot/usr/include/rfb/rfbconfig.h',
                            *['src/x11vnc/src/' + name for name in (
                                'connections.c', 'connections.h', 'pointer.c', 'pointer.h',
                                'xwrappers.c', 'inet.c', 'keyboard.c', 'keyboard.h',
                                'params.h', 'screen.c', 'x11vnc.h')]}
        if set(manifest.get('built_sources', {})) != required_sources:
            raise RuntimeError('Remote exporter build lacks the complete source manifest')
        for name, expected in manifest['built_sources'].items():
            if digest(self._inside(name)) != expected:
                raise RuntimeError(f'Remote exporter built source changed: {name}')
        if manifest.get('binary', {}).get('path') != 'bin/x11vnc':
            raise RuntimeError('Unexpected remote exporter binary path')
        self.binary = self._inside('bin/x11vnc')
        self.binary_sha256 = manifest['binary']['sha256']
        if self.binary.stat().st_size != manifest['binary']['size'] or digest(self.binary) != self.binary_sha256:
            raise RuntimeError('Remote exporter ELF differs from its build manifest')
        self.libdir = self._inside('sysroot/usr/lib/x86_64-linux-gnu')
        # ldd recorded absolute paths at build time. Interpret local paths
        # relative to that recorded build root, and resolve aliases in the
        # selected copy only. The original tree need not exist at runtime.
        build_root = Path(manifest['output'])
        if not build_root.is_absolute() or '..' in build_root.parts:
            raise RuntimeError('Remote exporter build record has an invalid output path')
        recorded_local = {}
        for name, value in manifest['linked_libraries'].items():
            location = Path(name)
            if location.is_relative_to(build_root):
                relative = location.relative_to(build_root)
                if '..' in relative.parts:
                    raise RuntimeError('Remote exporter build record contains an invalid library path')
                recorded_local[relative] = value
        self.libraries = {}
        for package in lock['runtime_packages'][1:]:
            path = self._inside('sysroot/' + package['member'].removeprefix('./'))
            if digest(path) != package['member_sha256']:
                raise RuntimeError('Remote exporter VNC library differs from its Debian source lock')
            self.libraries[str(path)] = package['member_sha256']
            if not any(value == package['member_sha256'] and self._inside(name) == path
                       for name, value in recorded_local.items()):
                raise RuntimeError('Remote exporter build did not link the locked VNC library')
        if len(self.libraries) != 2:
            raise RuntimeError('Remote exporter requires both locked VNC libraries')
        self.inputs = expected_inputs


class StockCapture(ExporterRuntime):
    """Use the checked Debian executable and VNC libraries as a read-only source."""

    def __init__(self):
        self.directory = (ROOT/'.local/remote').resolve(strict=True)
        self.novnc_assets = verify_novnc_assets()
        self.manifest_path = DEPENDENCY/'source.json'
        self.manifest_sha256 = digest(self.manifest_path)
        locked = json.loads(self.manifest_path.read_text())['runtime_packages']
        binary, *libraries = locked
        self.binary = self._inside(binary['member'].removeprefix('./'))
        self.binary_sha256 = binary['member_sha256']
        self.libdir = self._inside('usr/lib/x86_64-linux-gnu')
        self.libraries = {str(self._inside(item['member'].removeprefix('./'))): item['member_sha256']
                          for item in libraries}
        self.inputs = {str(self.manifest_path.relative_to(ROOT)): self.manifest_sha256}
        if (self.binary.name != 'x11vnc' or len(self.libraries) != 2 or
                any(digest(path) != checksum for path, checksum in
                    {str(self.binary): self.binary_sha256, **self.libraries}.items())):
            raise RuntimeError('Stock capture does not match the Debian package lock')


class HeadlessCapture(ExporterRuntime):
    """Luma's view-only adapter and the original Debian LibVNCServer runtime."""

    def __init__(self):
        self.directory = (ROOT/'.local/remote').resolve(strict=True)
        self.novnc_assets = verify_novnc_assets()
        self.manifest_path = self._inside('headless-capture.json')
        self.manifest_sha256 = digest(self.manifest_path)
        manifest = json.loads(self.manifest_path.read_text())
        self.inputs = {name: digest(ROOT/name) for name in (
            'remote/headless_capture.c', 'scripts/build-headless-capture.py',
            'dependencies/remote-exporter/source.json')}
        lock = json.loads((DEPENDENCY/'source.json').read_text())
        headers = next(row for row in lock['archives'] if row.get('package') == 'libvncserver-dev')
        library = next(row for row in lock['runtime_packages'] if row['file'].startswith('libvncserver1_'))
        self.binary = self._inside('headless-capture')
        self.binary_sha256 = digest(self.binary)
        server = self._inside(library['member'].removeprefix('./'))
        self.libdir = server.parent
        self.libraries = {str(server): library['member_sha256']}
        if (digest(server) != library['member_sha256'] or self.binary_sha256 != manifest['binary_sha256']
                or self.inputs != manifest['inputs'] or headers['sha256'] != manifest['headers_sha256']):
            raise RuntimeError('Rebuild the headless adapter with scripts/build-headless-capture.py')


class RemoteSupervisor:
    """One parent-created control peer; failure never transparently reconnects."""

    def __init__(self, runtime, source_epoch):
        self.source_epoch = source_epoch
        self.client = None
        self.snapshot = None
        self.peer_id = None
        try:
            self.client = ControlClient(runtime)
            reply = self.client.request('register_remote_supervisor', source_epoch=source_epoch)
            state = self._state(reply)
            peer = state.get('supervisor_peer_id')
            if (state.get('supervisor_required') is not True or
                    state.get('supervisor_expected_pid') != os.getpid() or
                    state.get('supervisor_pid') != os.getpid() or
                    type(peer) is not int or peer < 1):
                raise RuntimeError('Core did not bind this launcher as the remote supervisor')
            self.peer_id = peer
            self.snapshot = state
        except BaseException:
            self.close()
            raise

    def _state(self, reply):
        if not isinstance(reply, dict) or reply.get('status') != 'accepted' or reply.get('epoch') != self.client.epoch:
            raise RuntimeError('Remote supervisor request rejected or core epoch changed')
        state = reply.get('remote_input')
        if not isinstance(state, dict) or state.get('source_epoch') != self.source_epoch:
            raise RuntimeError('Remote supervisor source identity changed')
        if self.peer_id is not None and (state.get('supervisor_peer_id') != self.peer_id or
                                         state.get('supervisor_pid') != os.getpid()):
            raise RuntimeError('Remote supervisor peer identity changed')
        return state

    def check_connection(self):
        if self.client is None:
            raise RuntimeError('Remote supervisor control connection is closed')
        # This peer does not subscribe to events or leave requests outstanding.
        # EOF or unexpected unsolicited bytes invalidate it; never reauthenticate.
        try:
            if not select.select([self.client.socket], [], [], 0)[0]:
                return
            data = self.client.socket.recv(1, socket.MSG_PEEK)
        except OSError:
            self.close()
            raise
        self.close()
        raise RuntimeError('Remote supervisor control EOF' if not data else
                           'Unexpected remote supervisor control data')

    def source_failed(self, reason):
        if reason not in ('exporter_exited', 'session_shutdown',
                          'source_identity_mismatch', 'source_configuration_changed'):
            raise ValueError('Unsupported remote source failure reason')
        if self.client is None:
            raise RuntimeError('Remote supervisor control connection is closed')
        try:
            state = self._state(self.client.request('remote_input_source_failed',
                                source_epoch=self.source_epoch, reason=reason))
            if state.get('phase') != 'blocked' or state.get('allows_input') is not False:
                raise RuntimeError('Core did not permanently block the remote source')
            self.snapshot = state
            return state
        except BaseException:
            self.close()
            raise

    def status(self, check_cancel=None):
        return self._state(self.client.request('remote_input_status', check_cancel=check_cancel))

    def keyboard_layout_status(self, *, check_cancel=None):
        reply = self.client.request('remote_keyboard_layout_status', source_epoch=self.source_epoch,
                                    check_cancel=check_cancel)
        return reply['keyboard_layout'], self._state(reply)

    def commit_keyboard_layout(self, next_source, revision, applied):
        reply = self.client.request('remote_keyboard_layout_commit', source_epoch=self.source_epoch,
                                    next_source=next_source, revision=revision, applied=applied)
        if reply.get('status') == 'accepted':
            self.source_epoch = next_source
        self.snapshot = self._state(reply)
        return reply['keyboard_layout']

    def close(self):
        if self.client is not None:
            client, self.client = self.client, None
            try:
                client.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                client.close()
            except OSError:
                pass


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Check or select a local exporter build')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--activate-build', type=Path)
    mode.add_argument('--check-build', type=Path)
    mode.add_argument('--check-stock-capture', action='store_true')
    arguments = parser.parse_args()
    if arguments.activate_build is None:
        build = StockCapture() if arguments.check_stock_capture else ExporterBuild(arguments.check_build)
        result = dict(directory=str(build.directory), binary_sha256=build.binary_sha256,
                      build_manifest_sha256=build.manifest_sha256, libraries=build.libraries)
        if arguments.check_stock_capture:
            result['novnc_assets'] = build.novnc_assets
    else:
        result = activate_build(arguments.activate_build)
    print(json.dumps(result, indent=2))
