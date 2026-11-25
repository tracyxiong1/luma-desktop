"""Prepare and verify the private PipeWire runtime used for screen sharing."""
import argparse
from ctypes.util import find_library
from errno import EEXIST, ENOTEMPTY
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

from portal_frontend import verify as verify_portal
from portal_frontend_build import archive, digest

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT/'dependencies/screencast/pipewire-debs.sha256'
SOURCE = ROOT/'portal/screencast'
LIB = Path('usr/lib/x86_64-linux-gnu')
CONFIGS = ('pipewire.conf', 'portal-pipewire.conf', 'client.conf')
MODULES = ('protocol-native', 'access', 'client-node', 'link-factory', 'metadata')
PROGRAMS = ('pipewire', 'pw-link', 'pw-dump')
PAYLOAD = [*(Path('usr/bin')/program for program in PROGRAMS),
           *(LIB/'pipewire-0.3'/f'libpipewire-module-{module}.so' for module in MODULES),
           LIB/'spa-0.2/support/libspa-support.so']
ACCESS = LIB/'pipewire-0.3/libpipewire-module-luma-cast-access.so'
BUILD_FILES = [*PAYLOAD, Path('bin/publish'), ACCESS, *(Path('config')/name for name in CONFIGS)]


def inputs():
    return {str(path.relative_to(ROOT)): digest(path)
            for path in (LOCK, ROOT/'dependencies/portal/frontend.json', SOURCE/'publish.c', SOURCE/'access.c',
                         Path(__file__).resolve(), *(SOURCE/name for name in CONFIGS))}


def location(source_inputs):
    pin = hashlib.sha256(json.dumps(source_inputs, sort_keys=True).encode()).hexdigest()
    return ROOT/'.local/screencast'/pin


def verify():
    source_inputs = inputs()
    runtime = location(source_inputs)
    if not (runtime/'manifest.json').is_file():
        raise RuntimeError('ScreenCast runtime is missing. Run python3 scripts/screencast_runtime.py.')
    manifest = json.loads((runtime/'manifest.json').read_bytes())
    expected = manifest['files']
    if manifest['inputs'] != source_inputs or set(expected) != {str(path) for path in BUILD_FILES}:
        raise ValueError('ScreenCast runtime manifest does not match this checkout')
    for relative in BUILD_FILES:
        path = runtime/relative
        if path.is_symlink() or digest(path) != expected[str(relative)]:
            raise ValueError(f'ScreenCast runtime checksum mismatch: {relative}')
    return runtime


def extract_packages(destination, cache, *, sdk_only=False):
    for line in LOCK.read_text().splitlines():
        checksum, filename = line.split()
        if sdk_only and '-dev_' not in filename:
            continue
        deb = archive(cache, {'archive': filename, 'sha256': checksum,
                              'url': 'https://deb.debian.org/debian/pool/main/p/pipewire/'+filename})
        subprocess.run(['dpkg-deb', '-x', str(deb), str(destination)], check=True)


def compile_client(source, output, sdk, *, shared=False):
    portal = verify_portal()
    headers = sdk/'usr/include'
    subprocess.run(['/usr/bin/cc', '-std=gnu11', '-O2', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter',
                    *(['-shared', '-fPIC'] if shared else []),
                    '-isystem', str(headers/'pipewire-0.3'), '-isystem', str(headers/'spa-0.2'),
                    '-o', str(output), str(source), str(portal/LIB/'libpipewire-0.3.so.0')], check=True)


def prepare():
    source_inputs = inputs()
    target = location(source_inputs)
    if target.exists():
        return verify()
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.build-', dir=target.parent) as temporary:
        work = Path(temporary)
        cache = work/'debs'
        cache.mkdir()
        extracted = work/'extracted'
        extract_packages(extracted, cache)
        runtime = work/'runtime'
        for relative in PAYLOAD:
            destination = runtime/relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(extracted/relative, destination)
        (runtime/'config').mkdir()
        for name in CONFIGS:
            shutil.copyfile(SOURCE/name, runtime/'config'/name)
        (runtime/'bin').mkdir()
        compile_client(SOURCE/'publish.c', runtime/'bin/publish', extracted)
        compile_client(SOURCE/'access.c', runtime/ACCESS, extracted, shared=True)
        if inputs() != source_inputs:
            raise RuntimeError('ScreenCast build inputs changed during preparation')
        manifest = dict(inputs=source_inputs, files={str(path): digest(runtime/path) for path in BUILD_FILES})
        (runtime/'manifest.json').write_text(json.dumps(manifest, indent=2)+'\n')
        for path in (runtime/'manifest.json', *(runtime/path for path in BUILD_FILES)):
            path.chmod(0o555 if path.stat().st_mode & 0o111 else 0o444)
        try:
            runtime.rename(target)
        except OSError as error:
            if error.errno not in (EEXIST, ENOTEMPTY):
                raise
    return verify()


def environment(base, runtime, socket_directory):
    """Select only the session's isolated PipeWire socket, config and modules."""
    socket_directory = Path(socket_directory)
    info = socket_directory.lstat()
    if not (socket_directory.is_absolute() and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid() and not (info.st_mode & 0o077)):
        raise ValueError('The PipeWire socket directory must be private to the current user')
    portal = verify_portal()
    env = {key: value for key, value in base.items()
           if not key.startswith(('PIPEWIRE_', 'SPA_'))}
    env.update(PIPEWIRE_RUNTIME_DIR=str(socket_directory), PIPEWIRE_REMOTE='luma-screencast',
               PIPEWIRE_CONFIG_DIR=str(runtime/'config'), PIPEWIRE_MODULE_DIR=str(runtime/LIB/'pipewire-0.3'),
               SPA_PLUGIN_DIR=str(runtime/LIB/'spa-0.2'), LD_LIBRARY_PATH=str(portal/LIB))
    return env


def client_environment(base, runtime, directory):
    """Supply client libraries on hosts without PipeWire, keeping their media routing."""
    if find_library('pipewire-0.3') and (Path('/usr')/LIB/'pipewire-0.3/libpipewire-module-protocol-native.so').is_file():
        return base
    directory.mkdir(mode=0o700)
    library = 'libpipewire-0.3.so.0'
    (directory/library).symlink_to(verify_portal()/LIB/library)
    env = dict(base)
    env['LD_LIBRARY_PATH'] = os.pathsep.join(filter(None, (env.get('LD_LIBRARY_PATH'), str(directory))))
    env.setdefault('PIPEWIRE_CONFIG_DIR', str(runtime/'config'))
    env.setdefault('PIPEWIRE_MODULE_DIR', str(runtime/LIB/'pipewire-0.3'))
    env.setdefault('SPA_PLUGIN_DIR', str(runtime/LIB/'spa-0.2'))
    return env


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    options = parser.parse_args()
    print(verify() if options.check else prepare())
