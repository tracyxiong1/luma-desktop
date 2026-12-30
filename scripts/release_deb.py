"""Package co-installable, sealed release payloads for Debian systems."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

from release_archive import check_link


SYSTEM_ROOT = Path('/usr/lib/luma-desktop')
LAUNCHER_PACKAGE = 'luma-desktop-launcher'
LAUNCHER_VERSION = '0.1.3'
LAUNCHER_MODULES = (
    'application_model.py', 'control_client.py', 'control_frames.py', 'desktop_catalog.py',
    'fcitx_qt5.py', 'fcitx_xim.py', 'novnc_assets.py', 'orca_runtime.py', 'profile_record.py', 'release_archive.py',
    'release_deb.py', 'releasectl.py', 'stock_ime_runtime.py', 'terminal_session.py',
)
HOST_RUNTIME = ('bash', 'coreutils', 'dbus-bin', 'dbus-daemon', 'libcairo2', 'libegl1',
                'libfontconfig1', 'libgl1', 'libgl1-mesa-dri',
                'libpango-1.0-0', 'libpangocairo-1.0-0', 'libpangoft2-1.0-0', 'libxkbcommon0',
                'libxkbcommon-x11-0', 'libxres1', 'util-linux', 'x11-xkb-utils', 'xauth', 'xdotool', 'xvfb')
REMOTE_HOST_RUNTIME = ('liblzo2-2', 'libsasl2-2', 'x11-xserver-utils')
MEDIA_HOST_RUNTIME = ('libglib2.0-0 (>= 2.70.0)',)
VIDEO_HOST_RUNTIME = ('libbrotli1', 'libdw1', 'libffi8',
                      'libgnutls30', 'libgssapi-krb5-2', 'libnghttp2-14', 'libnspr4', 'libnss3',
                      'liborc-0.4-0', 'libpsl5', 'libpython3.11', 'libsqlite3-0', 'libssl3',
                      'libunwind8', 'libvpx7', 'libx11-6', 'libxdamage1', 'libxext6', 'libxfixes3',
                      'libxml2', 'zlib1g')
SCREENCAST_HOST_RUNTIME = ('libsystemd0',)
ORCA_HOST_RUNTIME = ('at-spi2-core', 'libasound2', 'libgstreamer-plugins-base1.0-0',
                     'libgstreamer1.0-0', 'libltdl7', 'libpulse0', 'libsndfile1', 'libwnck-3-0')
UPSTREAM_PORTAL_HOST_RUNTIME = (
    'libbz2-1.0', 'libcap2', 'libdw1', 'libffi8', 'libgcrypt20', 'libgpg-error0',
    'libjpeg62-turbo', 'liblz4-1', 'liblzma5', 'libogg0', 'libopus0', 'libpng16-16',
    'libudev1', 'libunwind8', 'libvorbis0a', 'libvorbisenc2', 'libzstd1',
)
LAUNCHER = '''#!/bin/sh
set -eu
script=$(readlink -f "$0")
prefix=$(dirname "$(dirname "$script")")
library="$prefix/lib/luma-desktop"
store="${XDG_STATE_HOME:-$HOME/.local/state}/luma-desktop/releases"
exec /usr/bin/python3 -B "$library/launcher/releasectl.py" --store "$store" --system-root "$library" "$@"
'''


def system_slot(manifest):
    name = manifest['name']
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]*', name):
        raise ValueError('Debian bundles require a lowercase name using letters, digits, dots or hyphens')
    return f'{name}-{manifest["payload"]["sha256"][:24]}'


def build_deb(output, version, description, dependencies, populate):
    if not re.fullmatch(r'[0-9][a-zA-Z0-9.+:~\-]*', version):
        raise ValueError('Invalid Debian package version')
    subprocess.run(['/usr/bin/dpkg', '--validate-version', version], check=True)
    architecture = subprocess.check_output(['/usr/bin/dpkg', '--print-architecture'], text=True).strip()
    output = output.expanduser().absolute()
    if os.path.lexists(output):
        raise FileExistsError(f'Package already exists: {output}')
    with tempfile.TemporaryDirectory(prefix='.deb-', dir=output.parent) as temporary:
        stage = Path(temporary)/'package'
        control = stage/'DEBIAN'
        control.mkdir(parents=True)
        metadata = populate(stage)
        package = metadata['package']
        (control/'control').write_text(
            f'Package: {package}\nVersion: {version}\nArchitecture: {architecture}\n'
            'Section: x11\nPriority: optional\nMaintainer: Luma Desktop project <luma@localhost>\n'
            f'Depends: {", ".join(dependencies)}\nDescription: {description}\n')
        archive = Path(temporary)/'output.deb'
        subprocess.run(['/usr/bin/dpkg-deb', '--root-owner-group', '-Zgzip', '-z1',
                        '--build', str(stage), str(archive)], check=True, stdout=subprocess.DEVNULL)
        with archive.open('rb') as handle:
            checksum = hashlib.file_digest(handle, 'sha256').hexdigest()
            os.fsync(handle.fileno())
        os.link(archive, output)
        fd = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return dict(**metadata, version=version, architecture=architecture,
                archive=str(output), sha256=checksum)


def launcher_deb(output, version):
    def populate(stage):
        files = stage/SYSTEM_ROOT.relative_to('/')/'launcher'
        files.mkdir(parents=True)
        for name in LAUNCHER_MODULES:
            shutil.copy2(Path(__file__).resolve().parent/name, files/name)
        wrapper = stage/'usr/bin/luma-desktop'
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text(LAUNCHER)
        wrapper.chmod(0o755)
        return dict(package=LAUNCHER_PACKAGE)

    return build_deb(output, version, 'Luma Desktop version selection and launcher',
                     ('coreutils', 'python3 (>= 3.11)'), populate)


def bundle_deb(directory, manifest, output, version, *, fingerprint):
    config = (directory/'.local/venv/pyvenv.cfg').read_text()
    match = re.search(r'^version = (\d+)\.(\d+)\.\d+$', config, re.M)
    if not match:
        raise ValueError('Could not identify the sealed Python runtime for Debian dependencies')
    major, minor = map(int, match.groups())
    python = (f'python3 (>= {major}.{minor})', f'python3 (<< {major}.{minor + 1})')
    locker = ('libpam0g', 'libwayland-client0') if (
        directory/'.local/session-lock/luma-lock').is_file() else ()
    with_video = 'video' in manifest.get('remote', {})
    with_screencast = 'screencast' in manifest
    with_upstream_portal = 'portal' in manifest
    with_orca = 'orca' in manifest
    remote = REMOTE_HOST_RUNTIME if 'remote' in manifest else ()
    media = MEDIA_HOST_RUNTIME if with_video or with_screencast else ('libglib2.0-0',)
    libc = (('libc6 (>= 2.36)',) if with_upstream_portal or with_orca else
            ('libc6 (>= 2.34)',) if with_video or with_screencast else ())
    video = VIDEO_HOST_RUNTIME if with_video else ()
    screencast = SCREENCAST_HOST_RUNTIME if with_screencast else ()
    portal = UPSTREAM_PORTAL_HOST_RUNTIME if with_upstream_portal else ()
    terminal_vte = manifest.get('terminal', {}).get('backend') == 'vte'
    gtk3 = ('libgtk-3-0',) if 'gtk3' in manifest or terminal_vte or with_orca else ()
    vte = ('libgnutls30', 'libicu72', 'libpcre2-8-0', 'libsystemd0',
           'shared-mime-info', 'gsettings-desktop-schemas') if terminal_vte else ()
    orca = ORCA_HOST_RUNTIME if with_orca else ()

    def populate(stage):
        payload = stage/'payload'
        shutil.copytree(directory, payload, symlinks=True)
        if fingerprint(payload) != manifest['payload']:
            raise ValueError('Sealed bundle changed while copying it for Debian packaging')
        payload.chmod(0o755)
        for path in payload.rglob('*'):
            name = path.relative_to(payload)
            if path.is_symlink():
                check_link(payload, name, path.readlink())
                continue
            mode = path.stat().st_mode
            if mode & 0o7000:
                raise ValueError(f'Privileged file mode in Debian bundle: {name}')
            # dpkg installs these files as root. Each desktop user must be
            # able to read the sealed content and run its executable files.
            public_mode = 0o555 if stat.S_ISDIR(mode) or mode & 0o111 else 0o444
            if stat.S_IMODE(mode) != public_mode:
                path.chmod(public_mode)

        system_manifest = dict(manifest, payload=fingerprint(payload))
        if system_manifest != manifest:
            metadata = payload/'bundle.json'
            metadata.unlink()
            metadata.write_text(json.dumps(system_manifest, indent=2)+'\n')
            metadata.chmod(0o444)
        slot = system_slot(system_manifest)
        destination = stage/SYSTEM_ROOT.relative_to('/')/'versions'/slot
        destination.parent.mkdir(parents=True)
        payload.rename(destination)
        destination.chmod(0o555)
        return dict(package=f'luma-desktop-release-{slot}', bundle=f'system:{slot}')

    dependencies = dict.fromkeys((f'{LAUNCHER_PACKAGE} (>= {LAUNCHER_VERSION})', *HOST_RUNTIME, *python,
                                 *locker, *remote, *media, *libc, *video, *screencast, *gtk3, *portal, *vte, *orca))
    return build_deb(output, version, 'Luma Desktop sealed release bundle', dependencies, populate)
