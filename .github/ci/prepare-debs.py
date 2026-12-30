"""Stage the project's locked Debian packages without changing the runner's apt sources."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
LOCAL = ROOT / '.local'
# Snapshot file IDs locate old packages after mirror rotation. Only the project's
# SHA-256 locks authorize an archive, including on a cache hit.
ARCHIVES = {}
for line in Path(__file__).with_name('debian-archives.txt').read_text().splitlines():
    snapshot, path = line.split()
    ARCHIVES[Path(path).name] = (snapshot, path)


def fetch(item):
    target, expected = item
    name = re.sub(r'_\d+%3a', '_', target.name)
    snapshot, path = ARCHIVES[name]
    if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == expected:
        return target
    source = path.split('/')[0]
    prefix = source[:4] if source.startswith('lib') else source[0]
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as work:
        download = Path(work) / name
        for url in (f'https://deb.debian.org/debian/pool/main/{prefix}/{path}',
                    f'https://snapshot.debian.org/file/{snapshot}'):
            result = subprocess.run(['curl', '-fsSL', '--retry', '3', '--max-time', '90',
                                     '--proto', '=https', '-o', download, url])
            if result.returncode == 0:
                if hashlib.sha256(download.read_bytes()).hexdigest() != expected:
                    raise ValueError(f'Checksum mismatch for {name}')
                download.replace(target)
                return target
    raise RuntimeError(f'Cannot download {name}')


def prepare(lock, cache, *, packages=None, unpack=None):
    pending = {}
    selected = set()
    for line in (ROOT / 'dependencies' / f'{lock}-packages.sha256').read_text().splitlines():
        digest, archive = line.split()
        name = Path(archive).name
        package = name.split('_')[0]
        if packages is None or package in packages:
            selected.add(package)
            pending[LOCAL / cache / name] = digest
    if not pending or (packages is not None and selected != packages):
        raise ValueError(f'Incomplete package lock for {lock}')
    with ThreadPoolExecutor(max_workers=5) as pool:
        for archive in pool.map(fetch, pending.items()):
            if unpack and not archive.name.startswith('libvncserver-dev_'):
                subprocess.run(['dpkg-deb', '-x', archive, LOCAL / unpack], check=True)
            print(f'Verified {archive.name}', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['unit', 'qt', 'desktop', 'devbox', 'applications'])
    mode = parser.parse_args().mode
    if mode == 'devbox':
        packages = (ROOT/'dependencies/devbox-compat.txt').read_text().splitlines()
        prepare('compat', 'compat-debs', packages=set(packages))
    elif mode == 'applications':
        prepare('xwayland-build', 'xwayland-debs')
        prepare('ime-backports', 'fcitx-backports-debs')
        prepare('fcitx5/xim-build', 'fcitx-backports-debs')
        prepare('fcitx5/qt5-build', 'fcitx-backports-debs')
        prepare('compat', 'compat-debs', unpack='compat',
                packages={'fcitx5-frontend-gtk4', 'fcitx5-frontend-qt5', 'libfcitx5-qt1', 'libfcitx5gclient2'})
    elif mode == 'qt':
        prepare('native', 'debs')
        prepare('qt-build', 'qt-build-debs')
        prepare('qt-gui-build', 'qt-gui-build-debs')
    else:
        remote = {'python3-websockify'}
        if mode == 'desktop':
            remote.update(['novnc', 'libvncserver1', 'libvncserver-dev'])
            # Debian LibVNCServer needs the release's turbo implementation. Ubuntu's
            # libjpeg62 has the same soname but breaks Tight updates in the 2x viewer.
            prepare('ci-desktop', 'remote-debs', packages={'libjpeg62-turbo'}, unpack='remote')
            prepare('native', 'debs', unpack='sysroot')
            prepare('terminal-vte', 'terminal-debs')
            prepare('locker-build', 'downloads/locker-headers')
        prepare('remote', 'remote-debs', packages=remote, unpack='remote')
