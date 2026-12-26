"""Validate and select project Gui/Wayland/xdg-shell for owned Qt processes only."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import shutil
import re

ROOT = Path(__file__).resolve().parents[1]
VERSION = '6.11.3'
PREFIX = ROOT / '.local/qt-wayland'
PREFIX_ENV = 'LUMA_QT_RUNTIME_PREFIX'
PATCH = 'dependencies/qt-wayland/0001-order-native-keys-before-ime.patch'
FOCUS_PATCH = 'dependencies/qt-wayland/0002-order-text-input-focus-activation.patch'
POINTER_FOCUS_PATCH = 'dependencies/qt-wayland/0003-order-pointer-after-focus-activation.patch'
RECEIPT_PATCH = 'dependencies/qt-wayland/0004-shell-input-receipts.patch'
ATSPI_PATCH = 'dependencies/qt-wayland/0005-preserve-atspi-key-copy-receipts.patch'
POPUP_PATCH = 'dependencies/qt-wayland/0006-shell-popup-authority.patch'
CONTEXT_PATCH = 'dependencies/qt-wayland/0007-shell-popup-context.patch'
DOCK_ENTRY_PATCH = 'dependencies/qt-wayland/0008-dock-keyboard-entry.patch'
POSITION_PATCH = 'dependencies/qt-wayland/0009-explicit-popup-position.patch'
ENTRY_ROOTS_PATCH = 'dependencies/qt-wayland/0010-shell-entry-roots.patch'
POINTER_MENU_PATCH = 'dependencies/qt-wayland/0011-pointer-menu-release.patch'
DESTROYED_RECEIPT_PATCH = 'dependencies/qt-wayland/0013-reject-destroyed-receipt-surface.patch'
POINTER_ENTER_PATCH = 'dependencies/qt-wayland/0014-preserve-first-wayland-pointer-move.patch'
ACCESSIBLE_POPUP_PATCH = 'dependencies/qt-wayland/0015-accessible-popup-without-cached-input.patch'
POINTER_DRAG_PATCH = 'dependencies/qt-wayland/0016-preserve-pointer-drag-serial.patch'
LIST_SELECTION_PATCH = 'dependencies/qt-wayland/0017-batch-file-list-selection-notifications.patch'
CARET_PATCH = 'dependencies/qt-wayland/0018-coalesce-duplicate-atspi-caret-events.patch'
TRANSIENT_PARENT_PATCH = 'dependencies/qt-wayland/0020-live-transient-parents.patch'
ATSPI_INPUT_ORDER_PATCH = 'dependencies/qt-wayland/0022-order-atspi-keys-before-pointer-input.patch'
DESKTOP_POINTER_PATCH = 'dependencies/qt-wayland/0023-desktop-pointer-selection-modifiers.patch'
PATCHES = (PATCH, FOCUS_PATCH, POINTER_FOCUS_PATCH, RECEIPT_PATCH, ATSPI_PATCH, POPUP_PATCH, CONTEXT_PATCH,
           DOCK_ENTRY_PATCH, POSITION_PATCH, ENTRY_ROOTS_PATCH, POINTER_MENU_PATCH,
           DESTROYED_RECEIPT_PATCH, POINTER_ENTER_PATCH, ACCESSIBLE_POPUP_PATCH, POINTER_DRAG_PATCH,
           LIST_SELECTION_PATCH, CARET_PATCH, TRANSIENT_PARENT_PATCH,
           ATSPI_INPUT_ORDER_PATCH, DESKTOP_POINTER_PATCH)
SOURCE_LOCK = 'dependencies/qt-wayland/source.json'
PROTOCOL = 'protocols/luma-shell-input-v1.xml'
BUILD_INPUTS = (*PATCHES, SOURCE_LOCK, PROTOCOL,
                'dependencies/qt-wayland/CMakeLists.txt', 'dependencies/qt-wayland/.cmake.conf',
                'dependencies/qt-wayland-sources.sha256', 'dependencies/qt-build-packages.txt',
                'dependencies/qt-build-packages.sha256', 'dependencies/build-tools.txt',
                'dependencies/qt-gui-build-packages.txt', 'dependencies/qt-gui-build-packages.sha256',
                'dependencies/native-packages.txt', 'dependencies/native-packages.sha256',
                'shell/gui_notify.cpp', 'shell/accessible_root.cpp', 'shell/gui_notify.map',
                'scripts/build-gui-notify.sh',
                'shell/requirements.txt', 'scripts/bootstrap-qt-wayland.sh', 'scripts/qt_runtime.py')
GUI_NOTIFY_FILE = 'libluma-gui-notify.so.1'
GUI_NOTIFY_SHA256_ENV = 'LUMA_GUI_NOTIFY_SHA256'
GUI_LIBRARY_ENV = 'LUMA_QT_GUI_LIBRARY'
GUI_SHA256_ENV = 'LUMA_QT_GUI_LIBRARY_SHA256'
PLUGIN_ENV = 'LUMA_QT_XDG_SHELL_PLUGIN'
PLUGIN_SHA256_ENV = 'LUMA_QT_XDG_SHELL_PLUGIN_SHA256'
PLUGIN_PATH = 'plugins/wayland-shell-integration/libxdg-shell.so'
_preloaded_gui = None


def digest(path):
    with Path(path).open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def file_info(path):
    return {'sha256': digest(path), 'bytes': Path(path).stat().st_size}


def source_lock():
    lock = json.loads((ROOT / SOURCE_LOCK).read_text())
    if lock['schema'] != 'luma.qt-wayland-source.v1' or lock['version'] != VERSION:
        raise ValueError('unsupported Qt source lock')
    if tuple(item['path'] for item in lock['patches']) != PATCHES:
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
    # Hash all sources, not just the patched files.
    return {'directory': str(directory), 'patched_files': actual, **tree_state(directory)}


def tree_state(directory):
    directory = Path(directory).resolve(strict=True)
    tree = hashlib.sha256()
    count = total = 0
    for path in sorted(directory.rglob('*')):
        if path.is_symlink():
            entry = {'link': os.readlink(path)}
            if path.is_file():
                entry['resolved_file'] = file_info(path)
        elif path.is_file():
            entry = file_info(path)
            total += entry['bytes']
        else:
            continue
        tree.update(json.dumps([str(path.relative_to(directory)), entry], sort_keys=True).encode() + b'\n')
        count += 1
    return {'tree_sha256': tree.hexdigest(), 'files': count, 'bytes': total}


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
    directory = Path(directory).resolve()
    work = directory.parent
    archives = {name: file_info(ROOT / '.local/downloads' / name) for name in source_lock()['archives']}
    if archives != source_lock()['archives']:
        raise ValueError('downloaded Qt archives differ from the lock')
    tools = [work / 'tools/usr/bin/cmake', ROOT / '.local/venv/bin/ninja',
             work / 'sysroot/usr/bin/wayland-scanner', Path('/usr/bin/cc'), Path('/usr/bin/c++'), Path('/usr/bin/readelf'),
             Path('/usr/bin/python3'), Path('/usr/bin/bash'), Path('/usr/bin/patch'), Path('/usr/bin/tar')]
    for name in ('cc1', 'cc1plus', 'as', 'ld', 'collect2'):
        value = subprocess.check_output(['/usr/bin/c++', '-print-prog-name=' + name], text=True).strip()
        tools.append(Path(shutil.which(value) or value))
    for name in ('moc', 'rcc', 'qvkgen'):
        tools.append(work / 'sdk/libexec' / name)
    link_inputs = {}
    for name in ('libstdc++.so', 'libgcc_s.so.1', 'libgcc.a', 'libgcc_eh.a',
                 'crtbeginS.o', 'crtendS.o', 'libc.so', 'libc.so.6', 'libm.so', 'libm.so.6'):
        value = Path(subprocess.check_output(['/usr/bin/c++', '-print-file-name=' + name], text=True).strip())
        link_inputs[name] = {'resolved': str(value.resolve(strict=True)), **file_info(value)}
    dependencies = {}
    for tool in tools:
        probe = subprocess.run(['/usr/bin/ldd', str(tool)], text=True, capture_output=True)
        if probe.returncode not in (0, 1):
            raise RuntimeError('Cannot inspect build tool libraries: ' + str(tool))
        for value in re.findall(r'(?:=>\s+|^\s*)(/[^\s]+)', probe.stdout, re.MULTILINE):
            path = Path(value)
            dependencies[str(path)] = {'resolved': str(path.resolve(strict=True)), **file_info(path)}
    builtin = Path(subprocess.check_output(['/usr/bin/c++', '-print-file-name=include'], text=True).strip())
    # SDK and native dependencies are unpacked into this build's private paths.
    # The complete trees, system headers and compiler inputs are checked again
    # after compilation. Do not trust a shared SDK merely because its archive is pinned.
    trees = {'sdk': work / 'sdk', 'sysroot': work / 'sysroot', 'tools': work / 'tools',
             'system_headers': Path('/usr/include'), 'compiler_headers': builtin,
             'vulkan_headers': work / 'vulkan-headers'}
    return {'inputs': inputs(runtime_libraries()), 'source': source_state(directory), 'archives': archives,
            'compiler_link_inputs': link_inputs, 'tool_runtime_dependencies': dependencies,
            'dependency_trees': {name: {'directory': str(path), **tree_state(path)} for name, path in trees.items()},
            'tools': {str(path): {'resolved': str(path.resolve()), **file_info(path)} for path in tools}}


def gui_features(path):
    return dict(re.findall(r'^#define (QT_FEATURE_\w+) (-?1)$', Path(path).read_text(), re.MULTILINE))


def elf_abi(path):
    raw = subprocess.check_output(['/usr/bin/readelf', '-W', '--dyn-syms', str(path)], text=True)
    defined = {}
    for line in raw.splitlines():
        fields = line.split(None, 7)
        if len(fields) != 8 or not re.fullmatch(r'\d+:', fields[0]):
            continue
        if fields[6] == 'UND' or fields[4] not in ('GLOBAL', 'WEAK', 'UNIQUE') or fields[5] not in ('DEFAULT', 'PROTECTED'):
            continue
        name = re.sub(r' \(\d+\)$', '', fields[7])
        defined[name] = {'type': fields[3], 'size': int(fields[2])}
    dynamic = subprocess.check_output(['/usr/bin/readelf', '-W', '-d', str(path)], text=True)
    return {'symbols': defined, 'soname': re.findall(r'\(SONAME\).*\[(.*?)\]', dynamic)}


def verify_gui_notify(path):
    """The Luma C ABI has its own SONAME. No Qt private symbols or Qt plugin dependency."""
    abi = elf_abi(path)
    dynamic = subprocess.check_output(['/usr/bin/readelf', '-W', '-d', str(path)], text=True)
    symbols = subprocess.check_output(['/usr/bin/readelf', '-W', '--dyn-syms', str(path)], text=True)
    needed = sorted(re.findall(r'\(NEEDED\).*\[(.*?)\]', dynamic))
    exports = {'luma_gui_notify_v1', 'luma_shell_accessible_root_v1'}
    dependencies = {'libQt6Core.so.6', 'libQt6Gui.so.6', 'libstdc++.so.6', 'libgcc_s.so.1',
                    'libc.so.6', 'ld-linux-x86-64.so.2'}
    if (abi['soname'] != [GUI_NOTIFY_FILE] or set(abi['symbols']) != exports
            or any(abi['symbols'][name]['type'] != 'FUNC' for name in exports)
            or needed != sorted(dependencies) or 'NODELETE' not in dynamic
            or 'PRIVATE_API' in symbols or 'RPATH' in dynamic or 'RUNPATH' in dynamic):
        raise RuntimeError('Unexpected Luma GUI notifier ABI or dependencies')
    return {**abi, 'needed': needed}


def runtime_output_paths(prefix):
    return {'Gui': prefix / 'lib/libQt6Gui.so.6',
            'WaylandClient': prefix / 'lib/libQt6WaylandClient.so.6',
            'XdgShell': prefix / PLUGIN_PATH,
            'GuiNotify': prefix / 'lib' / GUI_NOTIFY_FILE}


def verify_abi(prefix, libraries):
    report = {}
    required = {
        'Gui': ['luma_atspi_install_key_copy_factory_v1', 'luma_atspi_remove_key_copy_factory_v1',
                'luma_atspi_key_diagnostics_v1'],
        'WaylandClient': ['luma_input_install', 'luma_input_begin_notify', 'luma_input_end_notify',
                          'luma_input_current_receipt', 'luma_input_disabled', 'luma_input_diagnostics',
                          'luma_input_remove', 'luma_popup_capture_input_v1', 'luma_popup_capture_trigger_v1',
                          'luma_popup_release_capture_v1', 'luma_popup_begin_input_v1',
                          'luma_popup_begin_accessible_v1', 'luma_popup_bind_window_v1', 'luma_popup_cancel_v1',
                          'luma_popup_context_v1', 'luma_dock_entry_observe_v1',
                          'luma_dock_entry_unobserve_v1', 'luma_dock_entry_consume_v1'],
        'XdgShell': ['qt_plugin_instance', 'qt_plugin_query_metadata_v2', 'luma_popup_plugin_abi_v1'],
    }
    baseline_paths = runtime_output_paths(libraries.parent)
    for module, path in runtime_output_paths(prefix).items():
        if module == 'GuiNotify':
            continue  # The wheel has no Luma library. Verify this ABI separately.
        old_path = baseline_paths[module]
        baseline, candidate = elf_abi(old_path), elf_abi(path)
        if module == 'WaylandClient' and any(
                name.partition('@')[0] == 'luma_input_deliver_notify_v1' for name in candidate['symbols']):
            raise RuntimeError('Retired GUI notifier still exported by Qt WaylandClient')
        missing = sorted(set(baseline['symbols']) - set(candidate['symbols']))
        changed = []
        for symbol in sorted(set(baseline['symbols']) & set(candidate['symbols'])):
            old, new = baseline['symbols'][symbol], candidate['symbols'][symbol]
            if old['type'] != new['type'] or (old['type'] in ('OBJECT', 'TLS') and old['size'] != new['size']):
                changed.append({'symbol': symbol, 'baseline': old, 'candidate': new})
        for symbol in required[module]:
            if candidate['symbols'].get(symbol + '@@Qt_6', {}).get('type') != 'FUNC':
                missing.append(symbol + '@@Qt_6')
        report[module] = {'baseline_sha256': digest(old_path), 'candidate_sha256': digest(path),
                          'baseline_exports': len(baseline['symbols']),
                          'candidate_exports': len(candidate['symbols']),
                          'missing': missing, 'changed': changed,
                          'soname_matches': baseline['soname'] == candidate['soname']}
    report['passed'] = all(not item['missing'] and not item['changed'] and item['soname_matches']
                           for item in report.values())
    (prefix.parent / 'abi-check.json').write_text(json.dumps(report, indent=2) + '\n')
    if not report['passed']:
        raise RuntimeError('Qt ABI export check failed; see ' + str(prefix.parent / 'abi-check.json'))
    return report


def build_outputs(directory, prefix):
    work = Path(directory).resolve().parent
    sdk, build = work / 'sdk', work / 'build'
    configs = {'public': ('include/QtGui/qtgui-config.h', 'gui/qtgui-config.h'),
               'private': ('include/QtGui/6.11.3/QtGui/private/qtgui-config_p.h', 'gui/qtgui-config_p.h')}
    features = {}
    for name, (sdk_path, build_path) in configs.items():
        actual, expected = gui_features(build / build_path), gui_features(sdk / sdk_path)
        if actual != expected:
            raise RuntimeError('rebuilt Gui features differ from the pinned SDK: ' + name)
        features[name] = actual
    generated = ('CMakeCache.txt', 'compile_commands.json', 'build.ninja', 'config.summary')
    return {'abi': verify_abi(prefix, runtime_libraries()), 'gui_features': features,
            'gui_notify_abi': verify_gui_notify(runtime_output_paths(prefix)['GuiNotify']),
            'build_files': {name: file_info(build / name) for name in generated},
            'compiler_dependencies_sha256': hashlib.sha256(subprocess.check_output([
                str(ROOT / '.local/venv/bin/ninja'), '-C', str(build), '-t', 'deps'])).hexdigest()}


def validate_build(prefix, libraries):
    manifest = json.loads((prefix / 'build.json').read_text())
    library = prefix / 'lib/libQt6WaylandClient.so.6'
    actual_libraries = {name: file_info(path) for name, path in runtime_output_paths(prefix).items()}
    lock = source_lock()
    if (manifest['schema'] != 'luma.qt-wayland-build.v6' or manifest['version'] != VERSION
            or manifest['inputs'] != inputs(libraries)
            or manifest['source']['patched_files'] != lock['patched_files']
            or manifest['archives'] != lock['archives']
            or manifest['libraries'] != actual_libraries
            or manifest['library_sha256'] != digest(library)
            or manifest['library_bytes'] != library.stat().st_size
            or manifest['inputs_unchanged'] is not True):
        raise ValueError('Qt build inputs, source seal or library changed')
    return manifest


def mapped_qt_libraries(basename):
    """Read actual mapped objects before allowing PySide's DT_RPATH to choose Gui."""
    mapped = set()
    for line in Path('/proc/self/maps').read_text().splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) != 6:
            continue
        path = re.sub(r'\\([0-7]{3})', lambda match: chr(int(match[1], 8)), fields[5])
        if not Path(path).name.startswith(basename):
            continue
        if path.endswith(' (deleted)'):
            raise RuntimeError('A deleted Qt object is already mapped: ' + basename)
        device = tuple(int(part, 16) for part in fields[3].split(':'))
        mapped.add((str(Path(path).resolve()), device, int(fields[4])))
    return mapped


def mapped_gui_libraries():
    return mapped_qt_libraries('libQt6Gui.so')


def preload_python_gui():
    """Explicitly preload Gui and select its sealed xdg-shell plugin before Qt.

    No LD_PRELOAD is used: processes that do not invoke this project entry
    helper acquire neither a Gui library nor a project plugin search path.
    """
    global _preloaded_gui
    selected = os.environ.get(GUI_LIBRARY_ENV)
    expected = os.environ.get(GUI_SHA256_ENV)
    plugin_selected = os.environ.get(PLUGIN_ENV)
    plugin_expected = os.environ.get(PLUGIN_SHA256_ENV)
    values = (selected, expected, plugin_selected, plugin_expected)
    if all(value is None for value in values):
        return None
    if (not all(values) or not re.fullmatch(r'[0-9a-f]{64}', expected or '')
            or not re.fullmatch(r'[0-9a-f]{64}', plugin_expected or '')):
        raise RuntimeError('Incomplete or invalid project Qt Gui/plugin selection')
    library, plugin = Path(selected), Path(plugin_selected)
    if not library.is_absolute() or not plugin.is_absolute():
        raise RuntimeError('Project Qt Gui/plugin selection must use absolute paths')
    library, plugin = library.resolve(strict=True), plugin.resolve(strict=True)
    if plugin != library.parent.parent / PLUGIN_PATH:
        raise RuntimeError('Project Qt Gui and xdg-shell plugin do not share one prefix')
    if digest(library) != expected or digest(plugin) != plugin_expected:
        raise RuntimeError('Selected project Qt Gui/plugin changed')
    def identity(path):
        stat = path.stat()
        return (str(path), (os.major(stat.st_dev), os.minor(stat.st_dev)), stat.st_ino)
    exact, plugin_exact = identity(library), identity(plugin)
    if mapped_gui_libraries() - {exact}:
        raise RuntimeError('A different Qt Gui library is already mapped; preload before PySide QtGui')
    if mapped_qt_libraries('libxdg-shell.so') - {plugin_exact}:
        raise RuntimeError('A different xdg-shell plugin is already mapped')
    if _preloaded_gui is None or _preloaded_gui._name != str(library):
        import ctypes
        _preloaded_gui = ctypes.CDLL(str(library), mode=os.RTLD_GLOBAL | os.RTLD_NOW)
    if mapped_gui_libraries() != {exact}:
        raise RuntimeError('Actual Qt Gui mappings differ from the selected project library')
    plugin_root = str(plugin.parent.parent)
    inherited = [path for path in os.environ.get('QT_PLUGIN_PATH', '').split(os.pathsep)
                 if path and path != plugin_root]
    os.environ['QT_PLUGIN_PATH'] = os.pathsep.join([plugin_root, *inherited])
    return {'library': str(library), 'sha256': expected,
            'xdg_shell_plugin': str(plugin), 'xdg_shell_plugin_sha256': plugin_expected}


def load_gui_notify():
    """Bind the Luma notifier next to the already verified and mapped Gui."""
    import ctypes
    expected = os.environ.get(GUI_NOTIFY_SHA256_ENV, '')
    if _preloaded_gui is None or not re.fullmatch(r'[0-9a-f]{64}', expected):
        raise RuntimeError('No pinned Luma GUI notifier')
    path = Path(_preloaded_gui._name).with_name(GUI_NOTIFY_FILE)
    if path.is_symlink() or digest(path) != expected:
        raise RuntimeError('Luma GUI notifier changed')
    info = path.stat()
    exact = {(str(path), (os.major(info.st_dev), os.minor(info.st_dev)), info.st_ino)}
    if mapped_qt_libraries(GUI_NOTIFY_FILE) - exact:
        raise RuntimeError('A different Luma GUI notifier is already mapped')
    # CDLL releases the GIL even for dispatch on a QML loader thread.
    library = ctypes.CDLL(str(path), mode=ctypes.RTLD_LOCAL | os.RTLD_NOW)
    if mapped_qt_libraries(GUI_NOTIFY_FILE) != exact:
        raise RuntimeError('Unexpected Luma GUI notifier mapping')
    notify = library.luma_gui_notify_v1
    notify.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    notify.restype = ctypes.c_bool
    register_root = library.luma_shell_accessible_root_v1
    register_root.argtypes = [ctypes.c_void_p]
    register_root.restype = ctypes.c_bool
    return notify, register_root


def prepare(environment, mode):
    libraries = runtime_libraries()
    library = libraries / 'libQt6WaylandClient.so.6'
    search = [str(libraries)]
    metadata = {'mode': mode, 'version': VERSION}
    if mode == 'luma':
        try:
            # Keep this launch (and its restarts) on the exact build validated
            # here, even if bootstrap later switches the active symlink.
            requested = environment.get(PREFIX_ENV)
            prefix = (Path(requested).expanduser() if requested else PREFIX).resolve(strict=True)
            manifest = validate_build(prefix, libraries)
            library = prefix / 'lib/libQt6WaylandClient.so.6'
        except (OSError, ValueError, KeyError) as error:
            raise RuntimeError('Run scripts/bootstrap-qt-wayland.sh to rebuild the pinned Qt Gui/Wayland input fixes') from error
        search.insert(0, str(prefix / 'lib'))
        metadata['patch_sha256'] = digest(ROOT / PATCH)
        metadata['focus_patch_sha256'] = digest(ROOT / FOCUS_PATCH)
        metadata['pointer_focus_patch_sha256'] = digest(ROOT / POINTER_FOCUS_PATCH)
        metadata['pointer_enter_patch_sha256'] = digest(ROOT / POINTER_ENTER_PATCH)
        metadata['accessible_popup_patch_sha256'] = digest(ROOT / ACCESSIBLE_POPUP_PATCH)
        metadata['receipt_patch_sha256'] = digest(ROOT / RECEIPT_PATCH)
        metadata['atspi_patch_sha256'] = digest(ROOT / ATSPI_PATCH)
        metadata['popup_patch_sha256'] = digest(ROOT / POPUP_PATCH)
        metadata['context_patch_sha256'] = digest(ROOT / CONTEXT_PATCH)
        metadata['dock_entry_patch_sha256'] = digest(ROOT / DOCK_ENTRY_PATCH)
        metadata['transient_parent_patch_sha256'] = digest(ROOT / TRANSIENT_PARENT_PATCH)
        metadata['source_lock_sha256'] = digest(ROOT / SOURCE_LOCK)
        metadata['protocol_sha256'] = digest(ROOT / PROTOCOL)
        metadata['source_tree_sha256'] = manifest['source']['tree_sha256']
        metadata['build_manifest_sha256'] = digest(prefix / 'build.json')
        metadata['receipt_library'] = str(library.resolve())
        metadata['gui_library'] = str((prefix / 'lib/libQt6Gui.so.6').resolve())
        metadata['gui_library_sha256'] = manifest['libraries']['Gui']['sha256']
        metadata['gui_notify_sha256'] = manifest['libraries']['GuiNotify']['sha256']
        metadata['xdg_shell_plugin'] = str((prefix / PLUGIN_PATH).resolve())
        metadata['xdg_shell_plugin_sha256'] = manifest['libraries']['XdgShell']['sha256']
    elif mode != 'upstream':
        raise ValueError('unknown Qt Wayland mode')
    metadata['library_sha256'] = digest(library)
    selected = dict(environment)
    # Common application environments must never inherit Shell-only feed
    # admission. The Shell explicitly opts in after prepare(), before Qt init.
    selected.pop('LUMA_SHELL_INPUT_RECEIPTS', None)
    selected.pop(GUI_LIBRARY_ENV, None)
    selected.pop(GUI_SHA256_ENV, None)
    selected.pop(GUI_NOTIFY_SHA256_ENV, None)
    selected.pop(PLUGIN_ENV, None)
    selected.pop(PLUGIN_SHA256_ENV, None)
    # A prior explicit project selection must not survive upstream preparation.
    previous_plugin = environment.get(PLUGIN_ENV)
    if previous_plugin and Path(previous_plugin).is_absolute():
        previous_root = str(Path(previous_plugin).parent.parent)
        retained = [value for value in selected.get('QT_PLUGIN_PATH', '').split(os.pathsep)
                    if value and value != previous_root]
        if retained:
            selected['QT_PLUGIN_PATH'] = os.pathsep.join(retained)
        else:
            selected.pop('QT_PLUGIN_PATH', None)
    if mode == 'luma':
        if requested:
            selected[PREFIX_ENV] = str(prefix)
        selected[GUI_LIBRARY_ENV] = metadata['gui_library']
        selected[GUI_SHA256_ENV] = metadata['gui_library_sha256']
        selected[GUI_NOTIFY_SHA256_ENV] = metadata['gui_notify_sha256']
        selected[PLUGIN_ENV] = metadata['xdg_shell_plugin']
        selected[PLUGIN_SHA256_ENV] = metadata['xdg_shell_plugin_sha256']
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
        if any(str(base / ('lib/libQt6' + module + '.so.')) in maps
               for base in (old, PREFIX) for module in ('Gui', 'WaylandClient')) or any(
                   str(base / PLUGIN_PATH) in maps for base in (old, PREFIX)):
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
        manifest.update(schema='luma.qt-wayland-build.v6', version=VERSION, inputs_unchanged=True,
                        library_sha256=digest(library), library_bytes=library.stat().st_size,
                        libraries={name: file_info(path) for name, path in runtime_output_paths(args.prefix).items()},
                        generated=build_outputs(args.source_dir, args.prefix))
        temporary = args.prefix / 'build.json.tmp'
        temporary.write_text(json.dumps(manifest, indent=2) + '\n')
        temporary.replace(args.prefix / 'build.json')
    elif args.activate_prefix:
        activate(args.activate_prefix)
    else:
        _, metadata = prepare(os.environ, 'luma')
        print(json.dumps(metadata))
