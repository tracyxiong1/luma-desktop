"""Build the two native session helpers and reuse unchanged outputs."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT/'.local'
SYSROOT = LOCAL/'sysroot/usr'
LIBDIR = SYSROOT/'lib/x86_64-linux-gnu'
SCANNER = SYSROOT/'bin/wayland-scanner'
LOCKER_PACKAGES = ROOT/'dependencies/locker-build-packages.sha256'
BUILD_ENV = ('PATH', 'CPATH', 'C_INCLUDE_PATH', 'LIBRARY_PATH', 'LD_LIBRARY_PATH',
             'LD_RUN_PATH', 'LD_PRELOAD', 'GCC_EXEC_PREFIX', 'COMPILER_PATH', 'SOURCE_DATE_EPOCH')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def signature(paths):
    result = {}
    for path in sorted(set(paths)):
        info = Path(path).stat()
        result[str(path)] = [info.st_dev, info.st_ino, info.st_size, info.st_mode,
                             info.st_mtime_ns, info.st_ctime_ns]
    return result


def stamp_is_current(stamp, fixed, output):
    try:
        manifest = json.loads(stamp.read_text())
        return (manifest['build'] == fixed and manifest['dependencies']
                and manifest['dependencies'] == signature(manifest['dependencies'])
                and stat.S_ISREG(output.lstat().st_mode) and os.access(output, os.X_OK)
                and manifest['sha256'] == digest(output))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def extract_locker_headers(work):
    cache = LOCAL/'downloads/locker-headers'
    cache.mkdir(parents=True, exist_ok=True)
    archives = []
    for line in LOCKER_PACKAGES.read_text().splitlines():
        checksum, name = line.split()
        archive = cache/name
        if not archive.is_file():
            package, version, _ = name.removesuffix('.deb').rsplit('_', 2)
            with tempfile.TemporaryDirectory(prefix='download-', dir=cache) as download:
                subprocess.run(['apt-get', 'download', f'{package}={version}'], cwd=download, check=True)
                staged = Path(download)/name
                if digest(staged) != checksum:
                    raise ValueError(f'Locker package checksum mismatch: {name}')
                staged.replace(archive)
        if digest(archive) != checksum:
            raise ValueError(f'Locker package checksum mismatch: {name}')
        subprocess.run(['dpkg-deb', '-x', str(archive), str(work/'headers')], check=True)
        archives.append(archive)
    return archives


def compiler_inputs(depfile):
    # GCC escapes spaces and '#' in Make dependencies and doubles '$'.
    line = depfile.read_text(errors='surrogateescape').partition(':')[2]
    lexer = shlex.shlex(line.replace('\\\n', '').replace('$$', '$'), posix=True)
    lexer.quotes = lexer.commenters = ''
    lexer.whitespace_split = True
    return [ROOT/name for name in lexer]


def compile_helper(cc, work, output, sources, protocols, compile_flags, includes, link_flags, libraries):
    generated = []
    for xml in protocols:
        code = work/(xml.stem+'.c')
        for mode, target in (('client-header', work/(xml.stem+'-client.h')), ('private-code', code)):
            subprocess.run([SCANNER, mode, xml, target], cwd=ROOT, check=True)
        generated.append(code)

    objects, dependencies = [], set()
    for index, source in enumerate([*sources, *generated]):
        obj = work/f'{index}.o'
        deps = obj.with_suffix('.d')
        subprocess.run([cc, *compile_flags, *includes,
                        '-MD', '-MF', deps, '-MT', 'object', '-c', source, '-o', obj],
                       cwd=ROOT, check=True)
        dependencies.update(compiler_inputs(deps))
        objects.append(obj)
    linked = subprocess.check_output([cc, *link_flags, *objects, '-L', LIBDIR, *libraries,
                                      '-Wl,-t', '-o', output], cwd=ROOT)
    dependencies.update(ROOT/os.fsdecode(line) for line in linked.splitlines())
    for name in ('cc1', 'as', 'collect2', 'ld'):
        program = os.fsdecode(subprocess.check_output([cc, '-print-prog-name='+name], cwd=ROOT)).strip()
        tool = shutil.which(program)
        if tool:
            dependencies.add(Path(tool).absolute())
    return {path for path in dependencies if path.is_file() and not path.is_relative_to(work)}


def build(component):
    locker = component == 'session-lock'
    output = LOCAL/component/('luma-lock' if locker else 'libfiles-placement.so')
    protocols = ['ext-session-lock-v1'] if locker else [
        'luma-window-placement-v1', 'luma-folder-open-v1', 'ext-background-effect-v1',
        'xdg-foreign-unstable-v2',
    ]
    xml_files = [ROOT/'protocols'/f'{protocol}.xml' for protocol in protocols]
    if locker:
        sources = [ROOT/'session-lock'/f'{name}.c' for name in ('main', 'accessibility', 'auth', 'view')]
        compile_flags = ['-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-D_FORTIFY_SOURCE=2',
                         '-fstack-protector-strong']
        link_flags = ['-Wl,-z,relro,-z,now']
        libraries = ['-lwayland-client', '-lxkbcommon', '-l:libcairo.so.2', '-l:libpam.so.0', '-lm']
    else:
        sources = [ROOT/'files/window_placement_client.c']
        compile_flags = ['-fPIC', '-Wall', '-Wextra']
        link_flags = ['-shared', '-Wl,-z,defs']
        libraries = ['-lwayland-client', '-lm']

    cache = LOCAL/'native-helper-cache'
    cache.mkdir(parents=True, exist_ok=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    stamp = cache/f'{component}.json'
    with (cache/f'{component}.lock').open('a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        cc = shutil.which('cc')
        if not cc:
            raise FileNotFoundError('The C compiler cc is required')
        fixed_paths = [Path(__file__).resolve(), Path(cc), SCANNER, SYSROOT/'include', LIBDIR,
                       ROOT/'dependencies/native-packages.sha256', *sources, *xml_files]
        if locker:
            fixed_paths.append(LOCKER_PACKAGES)
        fixed = dict(inputs=signature(fixed_paths), environment={name: os.getenv(name) for name in BUILD_ENV})
        if stamp_is_current(stamp, fixed, output):
            print(f'{component}: using cached build', flush=True)
            return

        with tempfile.TemporaryDirectory(prefix=f'{component}-build.', dir=LOCAL) as temporary:
            work = Path(temporary)
            includes = ['-I', work, '-I', SYSROOT/'include']
            archives = []
            if locker:
                archives = extract_locker_headers(work)
                headers = work/'headers/usr/include'
                includes += ['-I', headers, '-I', headers/'cairo']
            start = time.time_ns()
            archives_before = signature(archives)
            built = work/output.name
            dependencies = signature(compile_helper(
                cc, work, built, sources, xml_files, compile_flags, includes, link_flags, libraries))
            if (fixed['inputs'] != signature(fixed_paths) or archives_before != signature(archives)
                    or any(info[-1] > start for info in dependencies.values())):
                raise RuntimeError('Native helper inputs changed during the build. Run it again.')
            manifest = work/'build.json'
            manifest.write_text(json.dumps(dict(build=fixed, dependencies=dependencies|archives_before,
                                                sha256=digest(built)), indent=2)+'\n')
            # Readers get a complete binary and the stamp is published last.
            built.replace(output)
            manifest.replace(stamp)
    print(f'{component}: rebuilt', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('component', choices=('files-placement', 'session-lock'))
    build(parser.parse_args().component)
