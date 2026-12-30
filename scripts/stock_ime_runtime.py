"""Check the original Debian Fcitx input method files."""
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
LIB = Path('usr/lib/x86_64-linux-gnu')
HOST_ADDONS = Path('/') / LIB / 'fcitx5'
HOST_GTK3 = LIB / 'gtk-3.0/3.0.0/immodules/im-fcitx5.so'
GTK4 = LIB / 'gtk-4.0'
GTK4_MODULE = GTK4 / '4.0.0/immodules/libim-fcitx5.so'
FILE_LOCK = 'dependencies/ime-stock-files.sha256'
PACKAGE_LOCK = 'dependencies/ime-host-packages.tsv'
BACKPORTS = Path('.local/fcitx-backports')
BACKPORTS_PACKAGES = 'dependencies/ime-backports-packages.sha256'
BACKPORTS_RECEIPT = 'dependencies/ime-backports-runtime.sha256'
XIM_SOURCE = 'ime/xim.cpp'
QT5_SOURCE = 'ime/qt5_input.cpp'


def default_runtime(product_root=ROOT):
    try:
        runtime = (product_root / 'dependencies/ime-runtime.txt').read_text().strip()
    except FileNotFoundError:
        return None  # Historical revisions predate the stock runtime default.
    if runtime != 'backports':
        raise ValueError(f'Invalid default Fcitx runtime: {runtime}')
    return runtime


def digest(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def verify_files(root, files, product_root):
    entries = {}
    for line in (product_root / FILE_LOCK).read_text().splitlines():
        sha, name = line.split('  ', 1)
        entries[Path(name)] = sha
    for name in files:
        path = root / name
        if path.is_symlink() or not path.is_file() or digest(path) != entries[name]:
            raise ValueError(f'Debian Fcitx file differs from its lock: {path}')


def verify_host(*, x11=False):
    files = [Path('usr/bin/fcitx5'), LIB / 'fcitx5/libclassicui.so', LIB / 'fcitx5/libwaylandim.so']
    if x11:
        files.append(HOST_GTK3)
    verify_files(Path('/'), files, ROOT)


def gtk4_path(product_root=ROOT):
    compat = product_root / '.local/compat'
    verify_files(compat, (GTK4_MODULE,), product_root)
    return compat / GTK4


def runtime_digest(runtime):
    runtime = runtime.resolve(strict=True)
    fingerprint = sha256()
    for path in sorted(runtime.rglob('*')):
        if path.is_symlink():
            if not path.resolve(strict=True).is_relative_to(runtime):
                raise ValueError(f'Fcitx runtime link leaves the original package tree: {path}')
            content = ('link', os.readlink(path))
        elif path.is_file():
            content = ('file', path.stat().st_mode & 0o111, digest(path))
        elif path.is_dir():
            continue
        else:
            raise ValueError(f'Invalid file in the Debian Fcitx runtime: {path}')
        item = (path.relative_to(runtime).as_posix(), content)
        fingerprint.update(json.dumps(item, ensure_ascii=True).encode() + b'\n')
    return fingerprint.hexdigest()


def verify_backports(runtime, product_root=ROOT):
    expected = (product_root / BACKPORTS_RECEIPT).read_text().strip()
    if runtime.is_symlink() or runtime_digest(runtime) != expected:
        raise ValueError(f'Debian Backports Fcitx differs from its lock: {runtime}')
    return expected


def bundle_metadata(product_root, *, runtime='system'):
    gtk4_path(product_root)
    result = dict(runtime=runtime, package_lock_sha256=digest(product_root / PACKAGE_LOCK),
                  file_lock_sha256=digest(product_root / FILE_LOCK))
    if runtime == 'backports':
        result['backports_packages_sha256'] = digest(product_root / BACKPORTS_PACKAGES)
        result['backports_runtime_sha256'] = verify_backports(product_root / BACKPORTS, product_root)
        if (product_root / XIM_SOURCE).is_file():
            from fcitx_xim import MODULE, load
            result['xim_sha256'] = digest(load(product_root) / MODULE)
        if (product_root / QT5_SOURCE).is_file():
            from fcitx_qt5 import MODULE as QT5_MODULE, load as load_qt5
            result['qt5_sha256'] = digest(load_qt5(product_root) / QT5_MODULE)
    elif runtime != 'system' or os.path.lexists(product_root / BACKPORTS):
        raise ValueError(f'Invalid Debian Fcitx runtime selection: {runtime}')
    return result


def observe_daemon(pid, root=Path('/'), *, xim=False):
    process = Path('/proc') / str(pid)
    binary = root / 'usr/bin/fcitx5'
    assert (process / 'exe').resolve(strict=True) == binary
    expected = {root / LIB / 'fcitx5' / name for name in ('libclassicui.so', 'libwaylandim.so')}
    if xim:
        if root != Path('/') and (root.parent.parent / XIM_SOURCE).is_file():
            from fcitx_xim import MODULE, load
            expected.add(load(root.parent.parent) / MODULE)
        else:
            expected.add(root / LIB / 'fcitx5/libxim.so')
    if root != Path('/'):
        for name in ('libFcitx5Config.so.6', 'libFcitx5Core.so.7', 'libFcitx5Utils.so.2'):
            expected.add((root / LIB / name).resolve(strict=True))
    mappings = (process / 'maps').read_text().splitlines()
    module_names = {path.name for path in expected}
    if xim:
        module_names.update(('libxim.so', 'liblumaxim.so'))
    actual = {Path(line.split(maxsplit=5)[-1]) for line in mappings if '/' in line}
    actual = {path.resolve(strict=True) for path in actual if path.name in module_names}
    assert actual == expected, actual
    if root == Path('/'):
        verify_host()
    else:
        verify_backports(root)
    return {str(path): digest(path) for path in sorted(actual | {binary})}


if __name__ == '__main__':
    verify_backports(Path(sys.argv[1]))
