#!/usr/bin/env python3
"""Exercise cold and incremental native builds using a private copy of the inputs."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import traceback

from releasectl import BUILD_CACHE, BundleWork, build as finish_release_build


ROOT = Path(__file__).resolve().parents[1]
TARGETS = {
    'files-placement': '.local/files-placement/libfiles-placement.so',
    'session-lock': '.local/session-lock/luma-lock',
}
SOURCES = ('scripts/build_native_helpers.py', 'scripts/build.sh', 'scripts/build-session-lock.sh',
           'scripts/build_release_cargo.py', 'scripts/env.sh', 'scripts/releasectl.py',
           'scripts/verify-native-build-cache.py')


def artifact(path):
    info = path.stat()
    return [info.st_ino, info.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()]


def check_release_cleanup(candidate, existing):
    # Supply finished binaries to the real assembly step without staging a version.
    local = candidate/'.local'
    scripts = candidate/'scripts'
    scripts.mkdir(parents=True)
    (scripts/'build.sh').write_text('test "$1" = --release && test -x "$CARGO_TARGET_DIR/release/luma-compositor"\n')
    for name in TARGETS.values():
        path = candidate/name
        path.parent.mkdir(parents=True)
        shutil.copy2(existing/name, path)
    core = 'target/release/luma-compositor'
    (candidate/core).parent.mkdir(parents=True)
    shutil.copy2(ROOT/core, candidate/core)
    cache = local/'native-helper-cache'
    shutil.copytree(existing/'.local/native-helper-cache', cache)
    for name in BUILD_CACHE:
        (local/name).symlink_to(local, target_is_directory=True)
    fonts = local/'fixtures/fonts'
    fonts.mkdir(parents=True)
    (local/'fonts-current').symlink_to(fonts, target_is_directory=True)
    for name in ('smithay', 'winit'):
        (local/f'{name}-patched').mkdir()
        (local/f'bootstrap-{name}.lock').touch()
    finish_release_build(candidate, 'release', BundleWork())
    assert not cache.exists()
    assert artifact(candidate/core)[2] == artifact(ROOT/core)[2]
    assert all(artifact(candidate/path)[2] == artifact(existing/path)[2] for path in TARGETS.values())


def main():
    directory = ROOT/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='native-helper-cache-', dir=directory))
    report = dict(passed=False, checks=[], sources={name: artifact(ROOT/name)[2] for name in SOURCES})
    print(base, flush=True)

    def record(name):
        report['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        with (base/'prepare.log').open('wb') as log:
            subprocess.run(['bash', 'scripts/build.sh', '--release'], cwd=ROOT, stdout=log,
                           stderr=subprocess.STDOUT, check=True)
        fixture = base/'checkout with spaces'
        for name in (*SOURCES, 'files/window_placement_client.c', 'dependencies/native-packages.sha256',
                     'dependencies/locker-build-packages.sha256'):
            destination = fixture/name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT/name, destination)
        for name in ('session-lock', 'protocols', '.local/sysroot', '.local/downloads/locker-headers'):
            shutil.copytree(ROOT/name, fixture/name, symlinks=True)

        def invoke(component, *, expected='rebuilt', fail=False):
            command = (['bash', 'scripts/build-session-lock.sh'] if component == 'session-lock' else
                       ['bash', '-c', 'source scripts/env.sh; exec /usr/bin/python3 -B '
                        'scripts/build_native_helpers.py files-placement'])
            process = subprocess.run(command, cwd=fixture, capture_output=True, text=True)
            if fail:
                assert process.returncode and 'invalid_luma_fixture' in process.stderr, process.stderr
                return
            assert process.returncode == 0, process.stderr
            assert process.stdout.splitlines()[-1] == f'{component}: {expected}', process.stdout

        def mutate(name, suffix):
            with (fixture/name).open('ab') as stream:
                stream.write(suffix)

        for component in TARGETS:
            invoke(component)
        first = {component: artifact(fixture/path) for component, path in TARGETS.items()}
        for component in TARGETS:
            invoke(component, expected='using cached build')
        assert first == {component: artifact(fixture/path) for component, path in TARGETS.items()}
        record('cold native outputs build and unchanged invocations leave both artifacts intact')

        mutate('protocols/luma-folder-open-v1.xml', b'\n<!-- cache check -->\n')
        invoke('files-placement')
        invoke('session-lock', expected='using cached build')
        mutate('session-lock/view.h', b'\n/* cache check */\n')
        invoke('session-lock')
        invoke('files-placement', expected='using cached build')
        record('a placement protocol and a locker header invalidate only their dependent helpers')

        mutate('.local/sysroot/usr/include/wayland-util.h', b'\n/* transitive cache check */\n')
        for component in TARGETS:
            invoke(component)
        record('a transitive SDK header triggers recompilation of both dependents')

        output = fixture/TARGETS['files-placement']
        original = artifact(output)
        output.write_bytes(b'incomplete output')
        invoke('files-placement')
        assert artifact(output)[2] == original[2]
        (fixture/TARGETS['session-lock']).unlink()
        invoke('session-lock')
        record('damaged or absent artifacts are rebuilt independently of the stored stamp')

        source = fixture/'files/window_placement_client.c'
        original_source, original_output = source.read_bytes(), artifact(output)
        mutate('files/window_placement_client.c', b'\n#error invalid_luma_fixture\n')
        invoke('files-placement', fail=True)
        assert artifact(output) == original_output
        source.write_bytes(original_source)
        with ThreadPoolExecutor(max_workers=3) as pool:
            # Capture all exit reports without ordering the competing processes.
            command = ['bash', '-c', 'source scripts/env.sh; exec /usr/bin/python3 -B '
                       'scripts/build_native_helpers.py files-placement']
            jobs = [pool.submit(subprocess.run, command, cwd=fixture, check=True,
                                capture_output=True, text=True) for _ in range(3)]
            messages = [job.result().stdout.strip() for job in jobs]
        assert messages.count('files-placement: rebuilt') == 1 and messages.count(
            'files-placement: using cached build') == 2
        assert artifact(output)[2] == original_output[2]
        assert not list((fixture/'.local').glob('*-build.*'))
        record('a failed build keeps the last artifact and concurrent retries publish a single replacement')

        check_release_cleanup(base/'assembly fixture', fixture)
        record('release assembly drops workspace cache metadata and keeps both native helpers')

        output_paths = list(TARGETS.values())+['target/release/luma-compositor']
        known = {name: artifact(ROOT/name) for name in output_paths}
        observations = []
        for attempt in range(2):
            start = time.monotonic()
            with (base/f'workspace-build-{attempt}.log').open('wb') as log:
                subprocess.run(['bash', 'scripts/build.sh', '--release'], cwd=ROOT, stdout=log,
                               stderr=subprocess.STDOUT, check=True)
            observations.append(time.monotonic()-start)
            log = (base/f'workspace-build-{attempt}.log').read_text(errors='replace')
            assert all(f'{component}: using cached build' in log for component in TARGETS), log[-2000:]
            assert known == {name: artifact(ROOT/name) for name in output_paths}
        report['workspace_wall_seconds'] = observations
        report['workspace_outputs'] = dict((name, data[2]) for name, data in known.items())
        record('two normal release builds reuse both native helpers and the existing Rust executable')
        report['passed'] = True
    except Exception:
        report['error'] = traceback.format_exc()
        print(report['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
