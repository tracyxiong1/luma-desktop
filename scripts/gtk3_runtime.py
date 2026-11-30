"""Select the checksum-pinned GTK3 libraries for this session's applications."""
import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIBRARIES = ('libgtk-3.so.0', 'libgdk-3.so.0')
INPUTS = (
    'dependencies/gtk3/source.sha256',
    'dependencies/gtk3/build-packages.txt',
    'dependencies/gtk3/build-packages.sha256',
    'dependencies/gtk3/0001-wayland-clear-transient-parent.patch',
    'dependencies/gtk3/0002-bound-symbolic-pixbuf-cache.patch',
    'dependencies/gtk3/0003-preserve-wayland-input-on-mouse-release.patch',
    'dependencies/gtk3/0004-release-x11-selection-windows.patch',
    'dependencies/gtk3/0005-preserve-wayland-transient-parent-inheritance.patch',
    'scripts/bootstrap-gtk3.sh',
    'scripts/gtk3_runtime.py',
)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def input_hashes():
    return {path: digest(ROOT / path) for path in INPUTS}


def destination(inputs):
    build_id = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    return ROOT / '.local/gtk3-builds' / build_id


def library_hashes(bundle):
    libraries = {}
    for name in LIBRARIES:
        path = bundle / 'lib' / name
        if not path.is_file() or path.is_symlink():
            raise ValueError(f'missing GTK3 build artifact {name}')
        libraries[name] = digest(path)
    return libraries


def load():
    inputs = input_hashes()
    bundle = destination(inputs)
    report = json.loads((bundle / 'build.json').read_text())
    libraries = library_hashes(bundle)
    if report != {'inputs': inputs, 'libraries': libraries}:
        raise ValueError('GTK3 build manifest or libraries differ')
    return {'libdir': str(bundle / 'lib'), 'libraries': libraries}


def apply(environment, runtime):
    if runtime is not None:
        paths = [runtime['libdir']]
        if path := environment.get('LD_LIBRARY_PATH'):
            paths.append(path)
        environment['LD_LIBRARY_PATH'] = ':'.join(paths)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--write-manifest', type=Path)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    inputs = input_hashes()
    if args.write_manifest:
        bundle = args.write_manifest
        data = {'inputs': inputs, 'libraries': library_hashes(bundle)}
        (bundle / 'build.json').write_text(json.dumps(data, indent=2) + '\n')
    elif args.check:
        print(json.dumps(load(), indent=2))
    else:
        print(destination(inputs))


if __name__ == '__main__':
    main()
