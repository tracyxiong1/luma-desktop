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
RECEIPT_PATCH = 'dependencies/qt-wayland/0004-shell-input-receipts.patch'
SOURCE_LOCK = 'dependencies/qt-wayland/source.json'
PROTOCOL = 'protocols/luma-shell-input-v1.xml'
BUILD_INPUTS = (PATCH, FOCUS_PATCH, POINTER_FOCUS_PATCH, RECEIPT_PATCH, SOURCE_LOCK, PROTOCOL,
                'dependencies/qt-wayland/CMakeLists.txt', 'dependencies/qt-wayland/.cmake.conf',
                'dependencies/qt-wayland-sources.sha256', 'dependencies/qt-build-packages.txt',
                'dependencies/qt-build-packages.sha256', 'dependencies/build-tools.txt',
                'shell/requirements.txt', 'scripts/bootstrap-qt-wayland.sh', 'scripts/qt_runtime.py')


def digest(path):
    with Path(path).open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def file_info(path):
    return {'sha256': digest(path), 'bytes': Path(path).stat().st_size}


def source_lock():
    lock = json.loads((ROOT / SOURCE_LOCK).read_text())
    if lock['schema'] != 'luma.qt-wayland-source.v1' or lock['version'] != VERSION:
        raise ValueError('unsupported Qt source lock')
    if [item['path'] for item in lock['patches']] != [PATCH, FOCUS_PATCH, POINTER_FOCUS_PATCH, RECEIPT_PATCH]:
        raise ValueError('Qt patch order changed')
    for item in [*lock['patches'], lock['protocol']]:
        if file_info(ROOT / item['path']) != {key: item[key] for key in ('sha256', 'bytes')}:
            raise ValueError('locked Qt input changed: ' + item['path'])
    if lock['protocol']['path'] != PROTOCOL:
        raise ValueError('unexpected Shell input protocol')
    expected = {line.split()[1]: line.split()[0] for line in
                (ROOT / 'dependencies/qt-wayland-sources.sha256').read_text().splitlines() if line.strip()}
    if expected != {name: item['sha256'] for name, item in lock['archives'].items()}:
        raise ValueError('Qt archive locks disagree')
    return lock


def source_state(directory):
    directory = Path(directory).resolve()
    lock = source_lock()
    actual = {name: file_info(directory / name) for name in lock['patched_files']}
    if actual != lock['patched_files']:
        raise ValueError('patched Qt source differs from the validated candidate')
    protocol = directory / 'src/plugins/platforms/wayland/luma-shell-input-v1.xml'
    if protocol.read_bytes() != (ROOT / PROTOCOL).read_bytes():
        raise ValueError('private Qt protocol differs from compositor protocol')
    # Include untouched source files as well: a change during compilation must
    # not be hidden by only checking the eight patched files.
    tree = hashlib.sha256()
    count = total = 0
    for path in sorted(directory.rglob('*')):
        if path.is_symlink():
            entry = {'link': os.readlink(path)}
        elif path.is_file():
            entry = file_info(path)
            total += entry['bytes']
        else:
            continue
        tree.update(json.dumps([str(path.relative_to(directory)), entry], sort_keys=True).encode() + b'\n')
        count += 1
    return {'directory': str(directory), 'patched_files': actual,
            'tree_sha256': tree.hexdigest(), 'files': count, 'bytes': total}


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
    source_lock()
    hashes = {name: digest(ROOT / name) for name in BUILD_INPUTS}
    for name in ('lib/libQt6Core.so.6', 'lib/libQt6Gui.so.6', 'lib/libQt6DBus.so.6',
                 'lib/libQt6WaylandClient.so.6', 'lib/libQt6Quick.so.6', 'lib/libQt6Qml.so.6',
                 'lib/libQt6QuickControls2.so.6', 'lib/libQt6QuickTemplates2.so.6',
                 'plugins/platforms/libqwayland.so', 'plugins/wayland-shell-integration/libxdg-shell.so'):
        hashes['wheel/' + name] = digest(libraries.parent / name)
    for name in ('PySide6/QtCore.abi3.so', 'PySide6/QtGui.abi3.so', 'PySide6/QtQuick.abi3.so',
                 'shiboken6/Shiboken.abi3.so', 'shiboken6/libshiboken6.abi3.so.6.11'):
        hashes['bindings/' + name] = digest(libraries.parents[2] / name)
    return hashes


def build_state(directory):
    archives = {name: file_info(ROOT / '.local/downloads' / name) for name in source_lock()['archives']}
    if archives != source_lock()['archives']:
        raise ValueError('downloaded Qt archives differ from the lock')
    tools = [ROOT / '.local/qt-build-tools/usr/bin/cmake', ROOT / '.local/venv/bin/ninja',
             ROOT / '.local/sysroot/usr/bin/wayland-scanner', Path('/usr/bin/cc'), Path('/usr/bin/c++'),
             ROOT / '.local/qt-sdk/include/QtGui/6.11.3/QtGui/qpa/qwindowsysteminterface_p.h',
             ROOT / '.local/qt-sdk/include/QtCore/qscopedpointer.h']
    return {'inputs': inputs(runtime_libraries()), 'source': source_state(directory), 'archives': archives,
            'tools': {str(path): {'resolved': str(path.resolve()), **file_info(path)} for path in tools}}


def validate_build(prefix, libraries):
    manifest = json.loads((prefix / 'build.json').read_text())
    library = prefix / 'lib/libQt6WaylandClient.so.6'
    lock = source_lock()
    if (manifest['schema'] != 'luma.qt-wayland-build.v2' or manifest['version'] != VERSION
            or manifest['inputs'] != inputs(libraries)
            or manifest['source']['patched_files'] != lock['patched_files']
            or manifest['archives'] != lock['archives']
            or manifest['library_sha256'] != digest(library)
            or manifest['library_bytes'] != library.stat().st_size
            or manifest['inputs_unchanged'] is not True):
        raise ValueError('Qt build inputs, source seal or library changed')
    return manifest


def prepare(environment, mode):
    libraries = runtime_libraries()
    library = libraries / 'libQt6WaylandClient.so.6'
    search = [str(libraries)]
    metadata = {'mode': mode, 'version': VERSION}
    if mode == 'luma':
        try:
            # Keep this launch (and its restarts) on the exact build validated
            # here, even if bootstrap later switches the active symlink.
            prefix = PREFIX.resolve(strict=True)
            manifest = validate_build(prefix, libraries)
            library = prefix / 'lib/libQt6WaylandClient.so.6'
        except (OSError, ValueError, KeyError) as error:
            raise RuntimeError('Run scripts/bootstrap-qt-wayland.sh to rebuild the pinned Qt input/focus/receipt fixes') from error
        search.insert(0, str(prefix / 'lib'))
        metadata['patch_sha256'] = digest(ROOT / PATCH)
        metadata['focus_patch_sha256'] = digest(ROOT / FOCUS_PATCH)
        metadata['pointer_focus_patch_sha256'] = digest(ROOT / POINTER_FOCUS_PATCH)
        metadata['receipt_patch_sha256'] = digest(ROOT / RECEIPT_PATCH)
        metadata['source_lock_sha256'] = digest(ROOT / SOURCE_LOCK)
        metadata['protocol_sha256'] = digest(ROOT / PROTOCOL)
        metadata['source_tree_sha256'] = manifest['source']['tree_sha256']
        metadata['build_manifest_sha256'] = digest(prefix / 'build.json')
        metadata['receipt_library'] = str(library.resolve())
    elif mode != 'upstream':
        raise ValueError('unknown Qt Wayland mode')
    metadata['library_sha256'] = digest(library)
    selected = dict(environment)
    # Common application environments must never inherit Shell-only feed
    # admission. The Shell explicitly opts in after prepare(), before Qt init.
    selected.pop('LUMA_SHELL_INPUT_RECEIPTS', None)
    search.extend(filter(None, environment.get('LD_LIBRARY_PATH', '').split(':')))
    selected['LD_LIBRARY_PATH'] = ':'.join(search)
    return selected, metadata


def activate(prefix):
    prefix = Path(prefix).resolve()
    validate_build(prefix, runtime_libraries())
    if prefix == PREFIX.resolve():
        raise ValueError('candidate prefix is already active')
    old = PREFIX.resolve()
    # Avoid changing a live process's library path, including later dlopen().
    unreadable_maps = []
    for process in Path('/proc').iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            maps = (process / 'maps').read_text()
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            # Same-UID agents (ssh/gpg/PAM) may be non-dumpable. They are not
            # ours to stop. Record the visibility boundary; keep all old ELF
            # files intact when switching the project-only prefix.
            unreadable_maps.append(int(process.name))
            continue
        if any(str(base / 'lib/libQt6WaylandClient.so.') in maps for base in (old, PREFIX)):
            raise RuntimeError('project Qt is still mapped by PID ' + process.name)
    temporary = PREFIX.with_name(f'.qt-wayland-next-{os.getpid()}')
    temporary.symlink_to(prefix)
    backup = None
    try:
        if PREFIX.exists() and not PREFIX.is_symlink():
            backup = prefix.parent / 'previous-runtime'
            PREFIX.rename(backup)
        temporary.replace(PREFIX)
    except BaseException:
        if backup is not None and not PREFIX.exists():
            backup.rename(PREFIX)
        raise
    finally:
        temporary.unlink(missing_ok=True)
    print(json.dumps({'active': str(PREFIX), 'target': str(prefix),
                      'previous': str(backup or old), 'unreadable_maps': unreadable_maps}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--libraries', action='store_true')
    parser.add_argument('--seal', action='store_true')
    parser.add_argument('--check-lock', action='store_true')
    parser.add_argument('--patches', action='store_true')
    parser.add_argument('--begin-build', type=Path)
    parser.add_argument('--source-dir', type=Path)
    parser.add_argument('--build-record', type=Path)
    parser.add_argument('--prefix', type=Path, default=PREFIX)
    parser.add_argument('--activate-prefix', type=Path)
    args = parser.parse_args()
    if args.libraries:
        print(runtime_libraries())
    elif args.check_lock:
        print(json.dumps(source_lock(), indent=2))
    elif args.patches:
        print('\n'.join(item['path'] for item in source_lock()['patches']))
    elif args.begin_build:
        if not args.build_record:
            parser.error('--begin-build requires --build-record')
        args.build_record.write_text(json.dumps(build_state(args.begin_build), indent=2) + '\n')
    elif args.seal:
        if not args.build_record or not args.source_dir:
            parser.error('--seal requires --build-record and --source-dir')
        manifest = json.loads(args.build_record.read_text())
        if manifest != build_state(args.source_dir):
            raise RuntimeError('Qt build inputs changed during compilation; refusing to seal')
        library = args.prefix / 'lib/libQt6WaylandClient.so.6'
        manifest.update(schema='luma.qt-wayland-build.v2', version=VERSION, inputs_unchanged=True,
                        library_sha256=digest(library), library_bytes=library.stat().st_size)
        temporary = args.prefix / 'build.json.tmp'
        temporary.write_text(json.dumps(manifest, indent=2) + '\n')
        temporary.replace(args.prefix / 'build.json')
    elif args.activate_prefix:
        activate(args.activate_prefix)
    else:
        _, metadata = prepare(os.environ, 'luma')
        print(json.dumps(metadata))
