"""Validate and select the project Qt Wayland build for owned Qt processes only."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
VERSION = '6.11.3'
PREFIX = ROOT / '.local/qt-wayland'
PATCH = 'dependencies/qt-wayland/0001-order-native-keys-before-ime.patch'
FOCUS_PATCH = 'dependencies/qt-wayland/0002-order-text-input-focus-activation.patch'
POINTER_FOCUS_PATCH = 'dependencies/qt-wayland/0003-order-pointer-after-focus-activation.patch'
BUILD_INPUTS = (PATCH, FOCUS_PATCH, POINTER_FOCUS_PATCH, 'dependencies/qt-wayland/CMakeLists.txt', 'dependencies/qt-wayland/.cmake.conf',
                'dependencies/qt-wayland-sources.sha256', 'dependencies/qt-build-packages.txt',
                'dependencies/qt-build-packages.sha256', 'dependencies/build-tools.txt',
                'shell/requirements.txt', 'scripts/bootstrap-qt-wayland.sh', 'scripts/qt_runtime.py')


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def runtime_libraries():
    info = json.loads(subprocess.check_output([
        str(ROOT / '.local/venv/bin/python'), '-c',
        'import json, PySide6; from PySide6.QtCore import qVersion, QLibraryInfo; '
        'print(json.dumps([PySide6.__version__, qVersion(), '
        'QLibraryInfo.path(QLibraryInfo.LibrariesPath)]))'], text=True))
    if info[:2] != [VERSION, VERSION]:
        raise RuntimeError(f'Qt/PySide must be {VERSION}; rebuild and validate before upgrading')
    return Path(info[2])


def inputs(libraries):
    hashes = {name: digest(ROOT / name) for name in BUILD_INPUTS}
    for name in ('lib/libQt6Core.so.6', 'lib/libQt6Gui.so.6', 'lib/libQt6DBus.so.6', 'lib/libQt6WaylandClient.so.6',
                 'plugins/platforms/libqwayland.so', 'plugins/wayland-shell-integration/libxdg-shell.so'):
        hashes['wheel/' + name] = digest(libraries.parent / name)
    return hashes


def prepare(environment, mode):
    libraries = runtime_libraries()
    library = libraries / 'libQt6WaylandClient.so.6'
    search = [str(libraries)]
    metadata = {'mode': mode, 'version': VERSION}
    if mode == 'luma':
        try:
            manifest = json.loads((PREFIX / 'build.json').read_text())
            library = PREFIX / 'lib/libQt6WaylandClient.so.6'
            if manifest['inputs'] != inputs(libraries) or manifest['library_sha256'] != digest(library):
                raise ValueError('build inputs or library changed')
        except (OSError, ValueError, KeyError) as error:
            raise RuntimeError('Run scripts/bootstrap-qt-wayland.sh to rebuild the pinned Qt input/focus fixes') from error
        search.insert(0, str(PREFIX / 'lib'))
        metadata['patch_sha256'] = digest(ROOT / PATCH)
        metadata['focus_patch_sha256'] = digest(ROOT / FOCUS_PATCH)
        metadata['pointer_focus_patch_sha256'] = digest(ROOT / POINTER_FOCUS_PATCH)
    elif mode != 'upstream':
        raise ValueError('unknown Qt Wayland mode')
    metadata['library_sha256'] = digest(library)
    selected = dict(environment)
    search.extend(filter(None, environment.get('LD_LIBRARY_PATH', '').split(':')))
    selected['LD_LIBRARY_PATH'] = ':'.join(search)
    return selected, metadata


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--libraries', action='store_true')
    parser.add_argument('--seal', action='store_true')
    args = parser.parse_args()
    if args.libraries:
        print(runtime_libraries())
    elif args.seal:
        manifest = {'version': VERSION, 'inputs': inputs(runtime_libraries()),
                    'library_sha256': digest(PREFIX / 'lib/libQt6WaylandClient.so.6')}
        temporary = PREFIX / 'build.json.tmp'
        temporary.write_text(json.dumps(manifest, indent=2) + '\n')
        temporary.replace(PREFIX / 'build.json')
    else:
        _, metadata = prepare(os.environ, 'luma')
        print(json.dumps(metadata))
