"""Build the locked portal executables without modifying the host."""
from errno import EEXIST, ENOTEMPTY
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT/'dependencies/portal/frontend-source.json'
UPSTREAM_LOCK = LOCK.with_name('upstream-source.json')
TARGETS = {
    'xdg-desktop-portal': 'src/xdg-desktop-portal',
    'xdg-document-portal': 'document-portal/xdg-document-portal',
    'xdg-permission-store': 'document-portal/xdg-permission-store',
}


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def checked(path, checksum):
    if path.is_symlink() or not path.is_file() or digest(path) != checksum:
        raise RuntimeError(f'Portal source build checksum mismatch: {path}')
    return path


def load(upstream=False):
    path = UPSTREAM_LOCK if upstream else LOCK
    lock = json.loads(path.read_text())
    schema = 'luma.portal-upstream-source.v1' if upstream else 'luma.portal-frontend-source.v2'
    if lock['schema'] != schema or set(lock['binaries']) != set(TARGETS):
        raise ValueError('Unsupported portal source lock')
    if upstream:
        if 'patches' in lock:
            raise ValueError('The upstream portal build uses the original release archive')
        lock['sdk_packages'] = json.loads(LOCK.read_text())['sdk_packages']
        return lock, []
    patches = [checked(path.parent/name, checksum) for name, checksum in lock['patches'].items()]
    return lock, patches


def location(upstream=False):
    if upstream:
        sdk = json.loads(LOCK.read_text())['sdk_packages']
        fingerprint = hashlib.sha256(UPSTREAM_LOCK.read_bytes() + json.dumps(sdk, sort_keys=True).encode())
        return ROOT/'.local/portal-upstream-builds'/fingerprint.hexdigest()/'xdg-desktop-portal'
    return ROOT/'.local/portal-builds'/('source-'+digest(LOCK))/'xdg-desktop-portal'


def verify(upstream=False):
    lock, _ = load(upstream)
    binary = location(upstream)
    for name, checksum in lock['binaries'].items():
        path = binary.with_name(name)
        if not path.exists():
            command = 'python3 scripts/portal_frontend.py' + (' --upstream' if upstream else '')
            raise RuntimeError(f'Portal executables are missing. Run {command}.')
        checked(path, checksum)
        if path.stat().st_mode & 0o7777 != 0o555:
            raise RuntimeError(f'Portal file mode mismatch: {path}')
    return binary


def archive(cache, item):
    path = cache/item['archive']
    if not path.exists():
        with tempfile.TemporaryDirectory(prefix='fetch-', dir=cache) as temp:
            download = Path(temp)/path.name
            if 'url' in item:
                with urlopen(item['url'], timeout=60) as response, download.open('wb') as output:
                    shutil.copyfileobj(response, output)
            else:
                subprocess.run(['apt-get', 'download', item['name']+'='+item['version']],
                               cwd=temp, check=True, timeout=120)
            checked(download, item['sha256'])
            download.replace(path)
    return checked(path, item['sha256'])


def build(work, stock, sandbox, lock, patches):
    cache = ROOT/'.local/portal-source-archives'
    cache.mkdir(parents=True, exist_ok=True)
    source = work/lock['source_directory']
    upstream = 'upstream_archive' in lock
    if upstream:
        subprocess.run(['tar', '-xJf', str(archive(cache, lock['upstream_archive'])), '-C', str(work)], check=True)
    else:
        inputs = work/'source'
        inputs.mkdir()
        for item in lock['source_archives']:
            shutil.copyfile(archive(cache, item), inputs/item['archive'])
        subprocess.run(['dpkg-source', '--no-check', '-x', str(inputs/lock['dsc']), str(source)], check=True)
        for patch in patches:
            subprocess.run(['patch', '--batch', '--forward', '--fuzz=0', '-p1', '-i', str(patch)],
                           check=True, cwd=source)

    # The SDK sits below the source directory so Meson's temporary library
    # search path is relative to the build, independent of the checkout path.
    sdk = source/'.luma-sdk'
    lib = Path('usr/lib/x86_64-linux-gnu')
    shutil.copytree(stock/lib, sdk/lib, symlinks=True)
    for directory, _, _ in os.walk(sdk):
        Path(directory).chmod(0o755)
    for item in lock['sdk_packages']:
        subprocess.run(['dpkg-deb', '-x', str(archive(cache, item)), str(sdk)], check=True)
    pkgconfig = sdk/lib/'pkgconfig'
    for pc in pkgconfig.glob('*.pc'):
        if pc.is_symlink():
            continue
        # This executable links shared libraries. Private pkg-config
        # dependencies describe static linking and aren't part of this SDK.
        contents = (line.replace('/usr', str(sdk/'usr')) for line in pc.read_text().splitlines()
                    if not line.startswith('Requires.private:'))
        pc.write_text('\n'.join(contents)+'\n')
    build_dir = work/'build'
    tools = sdk/'usr/bin'
    environment = dict(PATH=f'{tools}:{sandbox}/usr/bin:/usr/bin:/bin',
                       PYTHONPATH=str(sdk/'usr/lib/python3/dist-packages'),
                       PKG_CONFIG_LIBDIR=str(pkgconfig),
                       LD_LIBRARY_PATH=str(sdk/lib), LC_ALL='C.UTF-8', CC='/usr/bin/gcc',
                       SOURCE_DATE_EPOCH=str(lock['source_date_epoch']),
                       CFLAGS=f'-fstack-protector-strong -D_FORTIFY_SOURCE=2 -ffile-prefix-map={work}=/usr/src/luma-portal',
                       LDFLAGS='-Wl,-z,relro,-z,now')
    pipewire = [] if upstream else ['-Dpipewire=enabled']
    documentation = ['-Dman-pages=disabled', '-Dpytest=disabled'] if upstream else []
    subprocess.run([str(tools/'meson'), 'setup', str(build_dir), str(source),
                    '--prefix', '/usr', '--libexecdir', 'libexec', '--buildtype', 'release',
                    '-Dflatpak-interfaces-dir='+str(sdk/'usr/share/dbus-1/interfaces'),
                    '-Dsystemd=enabled', *pipewire, '-Dgeoclue=enabled',
                    '-Ddocbook-docs=disabled', '-Dlibportal=disabled', *documentation], env=environment, check=True)
    subprocess.run([str(tools/'ninja'), '-C', str(build_dir), '-j', '8', *TARGETS.values()],
                   env=environment, check=True)
    # Apply the same removal Meson uses for an installed executable.
    subprocess.run([sys.executable, '-c', """
import sys
from mesonbuild.scripts.depfixer import Elf
for path in sys.argv[1:]:
    with Elf(path, verbose=False) as elf:
        directories = {entry.encode() for value in (elf.get_rpath(), elf.get_runpath())
                       if value for entry in value.split(':')}
        elf.fix_rpath(path, directories, b'')
    with Elf(path, verbose=False) as elf:
        assert elf.get_rpath() is None and elf.get_runpath() is None
""", *(str(build_dir/target) for target in TARGETS.values())], env=environment, check=True)
    binaries = {name: build_dir/target for name, target in TARGETS.items()}
    subprocess.run(['/usr/bin/strip', '--strip-unneeded', *map(str, binaries.values())], check=True)
    return binaries


def prepare(stock, sandbox, upstream=False):
    lock, patches = load(upstream)
    target = location(upstream)
    if target.exists():
        return verify(upstream)
    target.parent.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='portal-build-', dir=ROOT/'.local') as temp:
        work = Path(temp)
        binaries = build(work, stock, sandbox, lock, patches)
        publish = work/'publish'
        publish.mkdir()
        for name, binary in binaries.items():
            destination = publish/name
            shutil.copyfile(checked(binary, lock['binaries'][name]), destination)
            destination.chmod(0o555)
        try:
            publish.rename(target.parent)
        except OSError as error:
            if error.errno not in (EEXIST, ENOTEMPTY):
                raise
    return verify(upstream)
