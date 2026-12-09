"""Prepare the unmodified new Portal and its private GLib on Debian 12."""
from errno import EEXIST, ENOTEMPTY
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile

from portal_frontend_build import archive, checked, digest

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT/'dependencies/portal/modern-source.json'
LIB = Path('usr/lib/x86_64-linux-gnu')
PROGRAMS = (
    'xdg-desktop-portal', 'xdg-document-portal', 'xdg-permission-store',
    'xdg-desktop-portal-validate-icon', 'xdg-desktop-portal-validate-sound',
    'xdg-desktop-portal-rewrite-launchers',
)
GLIB_LIBS = ('glib', 'gio', 'gobject', 'gmodule', 'gthread')
MEDIA_PLUGINS = ('audioconvert', 'audioresample', 'coreelements', 'ogg', 'opus', 'playback',
                 'typefindfunctions', 'vorbis', 'wavparse')
SCANNER = Path('gstreamer1.0/gstreamer-1.0/gst-plugin-scanner')


def load():
    lock = json.loads(LOCK.read_text())
    if lock['schema'] != 'luma.portal-modern-source.v1' or 'patches' in lock:
        raise ValueError('Unsupported upstream Portal lock')
    return lock


def location():
    return ROOT/'.local/portal-upstream-builds'/digest(LOCK)


def verify(directory=None):
    path = Path(directory) if directory else location()
    files = load()['files']
    programs = {'libexec/'+name for name in (*PROGRAMS, 'gio-launch-desktop', 'gst-plugin-scanner')}
    if not programs <= files.keys():
        raise ValueError('Upstream Portal runtime lock is incomplete')
    if path.is_symlink() or not path.is_dir():
        raise RuntimeError('Prepare the upstream runtime with python3 scripts/portal_frontend.py --upstream-version 1.22.1')
    actual = {entry.relative_to(path).as_posix() for entry in path.rglob('*')
              if entry.is_symlink() or not entry.is_dir()}
    if actual != files.keys():
        raise RuntimeError('Unexpected upstream Portal runtime contents')
    for name, checksum in files.items():
        entry = checked(path/name, checksum)
        executable = name.startswith('libexec/')
        if entry.stat().st_mode & 0o7777 != (0o555 if executable else 0o444):
            raise RuntimeError(f'Upstream Portal file mode mismatch: {name}')
    return path


def sdk_packages(lock):
    locks = LOCK.parent
    old_sdk = json.loads((locks/'frontend-source.json').read_text())['sdk_packages']
    old_runtime = json.loads((locks/'frontend.json').read_text())['packages']
    carried = {item['name'] for item in lock['sdk_packages']}
    for item in old_sdk:
        if item['name'] not in carried and not item['name'].startswith('libglib'):
            yield item
    for item in old_runtime:
        if item['name'] not in ('xdg-desktop-portal', 'fuse3'):
            yield item
    yield from lock['sdk_packages']


def build(work, publish, sandbox):
    lock = load()
    cache = ROOT/'.local/portal-source-archives'
    cache.mkdir(parents=True, exist_ok=True)
    sdk = work/'sdk'
    sdk.mkdir()
    for item in sdk_packages(lock):
        subprocess.run(['/usr/bin/dpkg-deb', '-x', str(archive(cache, item)), str(sdk)], check=True)
    for key in ('glib_archive', 'upstream_archive'):
        subprocess.run(['/usr/bin/tar', '-xJf', str(archive(cache, lock[key])), '-C', str(work)], check=True)
    pkgconfig = [sdk/LIB/'pkgconfig', sdk/'usr/share/pkgconfig']
    for directory in pkgconfig:
        for path in directory.glob('*.pc'):
            if not path.is_symlink():
                contents = [line.replace('/usr', str(sdk/'usr')) for line in path.read_text().splitlines()
                            if not line.startswith('Requires.private:')]
                path.write_text('\n'.join(contents)+'\n')
    tools = sdk/'usr/bin'
    sdk_libs = [sdk/LIB, sdk/'lib/x86_64-linux-gnu']
    portal_source = 'xdg-desktop-portal-'+lock['version']
    # A staging directory below the source lets Meson express temporary
    # build-time rpaths relatively before it installs the finished programs.
    stage = work/portal_source/'.luma-stage'
    native = work/'portal.ini'
    # The source uses full_path() as its default Bubblewrap command.
    # Keep a relocatable command name and put the locked tool on PATH.
    native.write_text("[binaries]\nbwrap = ['env', 'bwrap']\n")
    env = dict(PATH=f'{tools}:{sandbox}/usr/bin:/usr/bin:/bin', CC='/usr/bin/gcc',
               PYTHONPATH=str(sdk/'usr/lib/python3/dist-packages'), LC_ALL='C.UTF-8',
               PKG_CONFIG_LIBDIR=os.pathsep.join(map(str, pkgconfig)),
               LD_LIBRARY_PATH=os.pathsep.join(map(str, sdk_libs)),
               LIBRARY_PATH=os.pathsep.join(map(str, sdk_libs)),
               BISON_PKGDATADIR=str(sdk/'usr/share/bison'),
               CFLAGS=f'-ffile-prefix-map={work}=/usr/src/luma-portal -fstack-protector-strong -D_FORTIFY_SOURCE=2')
    common_link = ['-Wl,-z,relro,-z,now', *(f'-Wl,-rpath-link,{path}' for path in sdk_libs)]

    def meson(name, epoch, options, link_args):
        build_dir = work/(name+'-build')
        environment = dict(env, SOURCE_DATE_EPOCH=epoch)
        subprocess.run([str(tools/'meson'), 'setup', str(build_dir), str(work/name), '--prefix=/usr',
                        '--libdir=lib', '--libexecdir=libexec', '--buildtype=release', '--wrap-mode=nofallback',
                        '-Dc_link_args='+repr(link_args), *options], check=True, cwd=work, env=environment)
        subprocess.run([str(tools/'ninja'), '-C', str(build_dir), '-j', '8'], check=True, cwd=work, env=environment)
        subprocess.run([str(tools/'meson'), 'install', '-C', str(build_dir), '--no-rebuild', '--strip',
                        '--destdir', str(stage)], check=True, cwd=work, env=environment)

    meson('glib-'+lock['glib_version'], '1775155200',
          ['-Dtests=false', '-Dintrospection=disabled', '-Ddocumentation=false', '-Dman-pages=disabled',
           '-Dsysprof=disabled', '-Dselinux=enabled', '-Dlibmount=enabled'], common_link)
    glib_lib = stage/'usr/lib'
    for path in (glib_lib/'pkgconfig').glob('*.pc'):
        path.write_text(path.read_text().replace('prefix=/usr\n', f'prefix={stage}/usr\n'))
    env['PKG_CONFIG_LIBDIR'] = str(glib_lib/'pkgconfig')+os.pathsep+env['PKG_CONFIG_LIBDIR']
    env['LD_LIBRARY_PATH'] = str(glib_lib)+os.pathsep+env['LD_LIBRARY_PATH']
    env['PATH'] = str(stage/'usr/bin')+os.pathsep+env['PATH']
    meson(portal_source, '1781715086',
          ['--native-file', str(native), '-Dflatpak-interfaces-dir='+str(sdk/'usr/share/dbus-1/interfaces'),
           '-Dsystemd=enabled', '-Dgeoclue=enabled', '-Dgudev=enabled', '-Ddocumentation=disabled',
           '-Dman-pages=disabled', '-Dtests=disabled', '-Dsandboxed-image-validation=enabled',
           '-Dsandboxed-sound-validation=enabled'],
          [*common_link, '-Wl,--disable-new-dtags,-rpath,$ORIGIN/../lib'])

    collect(publish, stage, sdk)


def collect(publish, stage, sdk):
    (publish/'libexec').mkdir(parents=True)
    (publish/'lib/gstreamer-1.0').mkdir(parents=True)
    for name in PROGRAMS:
        shutil.copyfile(stage/'usr/libexec'/name, publish/'libexec'/name)
    shutil.copyfile(stage/'usr/libexec/gio-launch-desktop', publish/'libexec/gio-launch-desktop')
    for name in GLIB_LIBS:
        soname = f'lib{name}-2.0.so.0'
        shutil.copyfile(stage/'usr/lib'/soname, publish/'lib'/soname)
    shutil.copyfile(sdk/LIB/SCANNER, publish/'libexec/gst-plugin-scanner')
    for name in MEDIA_PLUGINS:
        plugin = f'libgst{name}.so'
        shutil.copyfile(sdk/LIB/'gstreamer-1.0'/plugin, publish/'lib/gstreamer-1.0'/plugin)

    # Carry the locked Debian dependencies in the ELF closure. Leave the
    # baseline system loader, libc and libraries outside that SDK on the host.
    linked = list((publish/'libexec').iterdir()) + list((publish/'lib/gstreamer-1.0').iterdir())
    search = (publish/'lib', sdk/LIB, sdk/'lib/x86_64-linux-gnu')
    with_sdk = dict(LC_ALL='C', LD_LIBRARY_PATH=os.pathsep.join(map(str, search)))
    for image in linked:
        result = subprocess.check_output(['/usr/bin/ldd', str(image)], env=with_sdk, text=True)
        for row in result.splitlines():
            fields = row.split()
            if len(fields) < 3 or fields[1] != '=>':
                continue
            soname, _, resolved, *_ = fields
            if resolved == 'not':
                raise RuntimeError(f'{image.name} could not resolve {soname}')
            resolved = Path(resolved)
            if resolved.is_relative_to(sdk):
                shutil.copyfile(resolved, publish/'lib'/soname)
    for path in publish.rglob('*'):
        if path.is_file():
            path.chmod(0o555 if path.parent == publish/'libexec' else 0o444)


def prepare(sandbox):
    target = location()
    if target.exists():
        return verify(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='upstream-portal-', dir=target.parent) as temp:
        work = Path(temp)
        publish = work/'publish'
        build(work, publish, sandbox)
        verify(publish)
        try:
            publish.rename(target)
        except OSError as error:
            if error.errno not in (EEXIST, ENOTEMPTY):
                raise
    return verify(target)


def environment(base, runtime, session):
    from portal_sandbox import verify as verify_sandbox

    env = dict(base)
    for name in ('GIO_LAUNCH_DESKTOP', 'XDP_VALIDATE_ICON_INSECURE', 'XDP_VALIDATE_SOUND_INSECURE'):
        env.pop(name, None)
    programs = runtime/'libexec'
    libraries = runtime/'lib'
    scanner = programs/'gst-plugin-scanner'
    bubblewrap = verify_sandbox()/'usr/bin/bwrap'
    sandbox_libraries = Path('/opt/luma-portal/lib')
    sandbox_scanner = sandbox_libraries.parent/scanner.name
    # The validators exec Bubblewrap with an empty environment. Give the
    # private launcher literal paths and retain all original namespace flags.
    validator_sandbox = session/'portal-validator-sandbox'
    command = [
        bubblewrap, '--ro-bind', libraries, sandbox_libraries, '--ro-bind', scanner, sandbox_scanner,
        '--setenv', 'LD_LIBRARY_PATH', sandbox_libraries, '--setenv', 'GST_PLUGIN_PATH_1_0', '',
        '--setenv', 'GST_PLUGIN_SYSTEM_PATH_1_0', sandbox_libraries/'gstreamer-1.0',
        '--setenv', 'GST_PLUGIN_SCANNER_1_0', sandbox_scanner,
        '--setenv', 'GST_REGISTRY_1_0', '/tmp/luma-gstreamer-registry.bin',
    ]
    with validator_sandbox.open('x') as script:
        script.write('#!/bin/sh\nexec '+shlex.join(map(str, command))+' "$@"\n')
    validator_sandbox.chmod(0o500)
    env.update(PATH=f"{programs}:{env.get('PATH', os.defpath)}",
               FLATPAK_BWRAP=str(validator_sandbox),
               XDP_VALIDATE_ICON=str(programs/'xdg-desktop-portal-validate-icon'),
               XDP_VALIDATE_SOUND=str(programs/'xdg-desktop-portal-validate-sound'))
    return env
