#!/usr/bin/env python3
"""Build the locked exporter experiment without installing or selecting it."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time
import traceback
import urllib.request

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[1]


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify(path, record):
    if path.stat().st_size != record['size'] or digest(path) != record['sha256']:
        raise ValueError(f'Locked size/SHA256 mismatch: {path}')


def download(record, directory, cache=None):
    target = directory / record['file']
    if cache is not None:
        source = cache / record['file']
        verify(source, record)
        shutil.copyfile(source, target)
        verify(target, record)
        return dict(file=record['file'], size=target.stat().st_size, sha256=record['sha256'], reused=True)
    partial = target.with_name(target.name + '.partial')
    with urllib.request.urlopen(record['url'], timeout=45) as response, partial.open('xb') as stream:
        total = 0
        while block := response.read(65536):
            total += len(block)
            if total > record['size']:
                raise ValueError(f'Download exceeds locked size: {record["file"]}')
            stream.write(block)
    verify(partial, record)
    partial.rename(target)
    return dict(file=record['file'], size=total, sha256=digest(target))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, default=ROOT / '.local/remote-exporter')
    parser.add_argument('--archives-from', type=Path, metavar='DIR',
                        help='reuse locked archives from an existing download directory')
    parser.add_argument('--jobs', type=int, default=4)
    args = parser.parse_args()
    if not 1 <= args.jobs <= 32:
        parser.error('--jobs must be 1..32')
    output = args.output_dir.absolute()
    local = ROOT / '.local'
    if not output.resolve().is_relative_to(local.resolve()) or output.resolve() == local.resolve():
        parser.error('--output-dir must be a new directory below this repository\'s .local')
    if os.path.lexists(output):
        parser.error(f'Output already exists; preserve it and choose a new path: {output}')
    output.mkdir(parents=True, mode=0o700)
    for name in ('downloads', 'sysroot', 'src', 'logs', 'bin'):
        (output / name).mkdir()
    lock = json.loads((BASE / 'source.json').read_text())
    inputs = [BASE / 'source.json', BASE / 'build.py', ROOT / 'scripts/bootstrap-remote-exporter.sh',
              *[BASE / row['file'] for row in lock['patches']]]
    source_hashes = {str(path.relative_to(ROOT)): digest(path) for path in inputs}
    result = dict(schema=1, passed=False, command=sys.argv, output=str(output),
                  started_utc=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                  inputs=source_hashes, commands=[], runtime_packages=[],
                  dsc_signature_verified=False, debian_bit_reproducible=False,
                  libvncserver_rebuilt=False, product_launcher_changed=False)
    environment = dict(os.environ)
    for name in ('CFLAGS', 'CXXFLAGS', 'CPPFLAGS', 'LDFLAGS', 'LD_PRELOAD',
                 'LD_LIBRARY_PATH', 'PKG_CONFIG_PATH', 'PKG_CONFIG_LIBDIR',
                 'PKG_CONFIG_SYSROOT_DIR', 'CONFIG_SITE'):
        environment.pop(name, None)
    environment.update(LC_ALL='C', CONFIG_SITE='/dev/null')

    def run(argv, label, cwd=output):
        log = output / 'logs' / f'{len(result["commands"]):02d}-{label}.log'
        record = dict(argv=[str(a) for a in argv], cwd=str(cwd), log=str(log.relative_to(output)))
        result['commands'].append(record)
        print(label, flush=True)
        with log.open('wb') as stream:
            process = subprocess.run(record['argv'], cwd=cwd, env=environment,
                                     stdout=stream, stderr=subprocess.STDOUT)
        record['returncode'] = process.returncode
        if process.returncode:
            raise RuntimeError(f'{label} failed ({process.returncode}); see {log}')
        return log

    try:
        if subprocess.check_output(['dpkg', '--print-architecture'], text=True).strip() != lock['architecture']:
            raise RuntimeError('This lock is for amd64 only')
        result['tools'] = {}
        for tool in ('gcc', 'make', 'autoconf', 'automake', 'libtoolize', 'pkg-config', 'dpkg-source', 'patch'):
            path = shutil.which(tool)
            if not path:
                raise RuntimeError(f'Missing host build prerequisite: {tool}')
            version = subprocess.check_output([path, '--version'], text=True).splitlines()[0]
            result['tools'][tool] = dict(path=path, sha256=digest(path), version=version)
        for row in lock['patches']:
            verify(BASE / row['file'], row)
        # Verify the current product's archives AND their installed ELF members.
        # These are prerequisites, never silently downloaded/replaced by this tool.
        for row in lock['runtime_packages']:
            package, installed = ROOT / row['cache'], ROOT / row['installed']
            verify(package, row)
            archive = subprocess.check_output(['dpkg-deb', '--fsys-tarfile', str(package)])
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                member = tar.extractfile(row['member'])
                member_hash = hashlib.file_digest(member, 'sha256').hexdigest()
            if member_hash != row['member_sha256'] or digest(installed) != member_hash:
                raise ValueError(f'Installed package member differs from locked archive: {installed}')
            result['runtime_packages'].append(dict(file=row['file'], archive_sha256=digest(package),
                installed=str(installed), installed_sha256=digest(installed), member_sha256=member_hash))
            run(['dpkg-deb', '-x', package, output / 'sysroot'], 'extract-' + row['file'])
        with ThreadPoolExecutor(max_workers=4) as executor:
            result['downloads'] = list(executor.map(
                lambda row: download(row, output / 'downloads', args.archives_from), lock['archives']))
        for row in lock['archives']:
            if row['kind'] == 'build-deb':
                package = output / 'downloads' / row['file']
                fields = subprocess.check_output(['dpkg-deb', '-f', str(package), 'Package', 'Version', 'Architecture'], text=True)
                if f'Package: {row["package"]}\n' not in fields or f'Version: {row["version"]}\n' not in fields:
                    raise ValueError(f'Unexpected package metadata: {package}')
                run(['dpkg-deb', '-x', package, output / 'sysroot'], 'extract-' + row['file'])
        libdir = output / 'sysroot/usr/lib/x86_64-linux-gnu'
        # Runtime dependencies besides LibVNC remain host-provided. Resolve only
        # dangling development linker links by SONAME, and record exact targets.
        cache = subprocess.check_output(['/sbin/ldconfig', '-p'], text=True)
        sonames = {m[0]: Path(m[1]) for m in re.findall(r'^\s*(\S+) \(libc6,x86-64[^)]*\) => (\S+)$', cache, re.M)}
        result['host_link_libraries'] = {}
        result['unavailable_host_link_libraries'] = []
        for link in sorted(libdir.glob('*.so')):
            if not link.is_symlink() or link.exists():
                continue
            target = link.readlink().name
            match = re.match(r'(.+\.so\.\d+)', target)
            replacement = sonames.get(match[1]) if match else None
            if not replacement or not replacement.exists():
                # An optional feature may be omitted by configure or use the
                # locked development package's static archive. Do not invent a
                # runtime library; the final ldd check rejects unresolved ELF.
                result['unavailable_host_link_libraries'].append(dict(link=link.name, target=target))
                continue
            link.unlink()
            link.symlink_to(replacement.resolve())
            result['host_link_libraries'][link.name] = dict(path=str(replacement.resolve()), sha256=digest(replacement))
        for row in lock['source_packages']:
            run(['dpkg-source', '--no-check', '-x', output / 'downloads' / row['dsc'],
                 output / 'src' / row['directory']], 'source-' + row['name'])
        source = output / 'src/x11vnc'
        for row in lock['patches']:
            run(['patch', '-p1', '--batch', '--fuzz=0', '-i', BASE / row['file']], 'apply-' + Path(row['file']).stem, source)
        host_pc_dirs = subprocess.check_output(['pkg-config', '--variable=pc_path', 'pkg-config'],
                                              env=environment, text=True).strip()
        result['host_pkg_config_files'] = {str(path): digest(path) for directory in host_pc_dirs.split(os.pathsep)
                                          for path in sorted(Path(directory).glob('*.pc'))}
        environment.update(CC='gcc', CPPFLAGS=f'-I{output}/sysroot/usr/include',
                           LDFLAGS=f'-L{libdir}', LD_LIBRARY_PATH=str(libdir),
                           PKG_CONFIG_PATH=str(libdir / 'pkgconfig'),
                           PKG_CONFIG_LIBDIR=str(libdir / 'pkgconfig') + os.pathsep + host_pc_dirs,
                           PKG_CONFIG_SYSROOT_DIR=str(output / 'sysroot'), CFLAGS=lock['cflags'])
        result['build_environment'] = {name: environment[name] for name in (
            'CC', 'CPPFLAGS', 'LDFLAGS', 'LD_LIBRARY_PATH', 'PKG_CONFIG_PATH', 'PKG_CONFIG_LIBDIR',
            'PKG_CONFIG_SYSROOT_DIR', 'CFLAGS', 'CONFIG_SITE', 'LC_ALL')}
        run(['autoreconf', '-fi'], 'autoreconf', source)
        run(['./configure', *lock['configure']], 'configure', source)
        run(['make', f'-j{args.jobs}'], 'make', source)
        binary = output / 'bin/x11vnc'
        shutil.copy2(source / 'src/x11vnc', binary)
        result['binary'] = dict(path='bin/x11vnc', size=binary.stat().st_size, sha256=digest(binary))
        result['built_sources'] = {str(p.relative_to(output)): digest(p) for p in [
            source / 'config.h', output / 'sysroot/usr/include/rfb/rfbconfig.h',
            *[source / 'src' / p for p in ('connections.c', 'connections.h', 'pointer.c', 'pointer.h',
                                            'xwrappers.c', 'inet.c', 'keyboard.c', 'keyboard.h', 'params.h',
                                            'screen.c', 'x11vnc.h')]]}
        ldd_log = run(['ldd', binary], 'ldd')
        if 'not found' in ldd_log.read_text():
            raise RuntimeError('Built binary has unresolved runtime libraries')
        libraries = re.findall(r'=> (/\S+) \(', ldd_log.read_text())
        result['linked_libraries'] = {path: digest(path) for path in libraries}
        for row in lock['runtime_packages'][1:]:
            expected = str(output / 'sysroot' / row['member'].removeprefix('./'))
            candidates = [p for p in libraries if Path(p).resolve() == Path(expected).resolve()]
            if not candidates or any(digest(p) != row['member_sha256'] for p in candidates):
                raise ValueError(f'Built binary does not load locked library: {expected}')
        result['passed'] = True
    except BaseException:
        result['traceback'] = traceback.format_exc()
        print(result['traceback'], file=sys.stderr)
    finally:
        result['input_changes'] = [name for name, value in source_hashes.items() if digest(ROOT / name) != value]
        result['inputs_unchanged'] = not result['input_changes']
        result['passed'] = result['passed'] and result['inputs_unchanged']
        result['ended_utc'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        (output / 'build.json').write_text(json.dumps(result, indent=2) + '\n')
        print(output / 'build.json', flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
