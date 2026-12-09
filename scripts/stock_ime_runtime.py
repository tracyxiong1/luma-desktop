"""Check the Debian Fcitx files used by the system input method option."""
from hashlib import file_digest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIB = Path('usr/lib/x86_64-linux-gnu')
HOST_ADDONS = Path('/') / LIB / 'fcitx5'
HOST_GTK3 = LIB / 'gtk-3.0/3.0.0/immodules/im-fcitx5.so'
GTK4 = LIB / 'gtk-4.0'
GTK4_MODULE = GTK4 / '4.0.0/immodules/libim-fcitx5.so'
FILE_LOCK = 'dependencies/ime-stock-files.sha256'
PACKAGE_LOCK = 'dependencies/ime-host-packages.tsv'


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


def bundle_metadata(product_root):
    gtk4_path(product_root)
    return dict(runtime='system', package_lock_sha256=digest(product_root / PACKAGE_LOCK),
                file_lock_sha256=digest(product_root / FILE_LOCK))


def observe_daemon(pid):
    process = Path('/proc') / str(pid)
    binary = Path('/usr/bin/fcitx5')
    assert (process / 'exe').resolve(strict=True) == binary
    expected = {HOST_ADDONS / name for name in ('libclassicui.so', 'libwaylandim.so')}
    mappings = (process / 'maps').read_text().splitlines()
    module_names = {path.name for path in expected}
    actual = {Path(line.split(maxsplit=5)[-1]) for line in mappings if '/' in line}
    actual = {path.resolve(strict=True) for path in actual if path.name in module_names}
    assert actual == expected, actual
    verify_host()
    return {str(path): digest(path) for path in sorted(actual | {binary})}
