"""Select the Fcitx GTK4 frontend built from the current dependency lock."""
import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = Path('4.0.0/immodules/libim-fcitx5.so')
INPUTS = (
    'dependencies/fcitx-gtk4/source.sha256',
    'dependencies/fcitx-gtk4/build-packages.sha256',
    'dependencies/fcitx-gtk4/0001-discard-x11-preedit-on-focus-out.patch',
    'dependencies/gtk3/build-packages.sha256',
    'dependencies/compat-packages.sha256',
    'scripts/bootstrap-fcitx-gtk4.sh',
    'scripts/fcitx_gtk4_runtime.py',
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_inputs():
    return {name: digest(ROOT/name) for name in INPUTS}


def destination(inputs):
    build_id = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    return ROOT/'.local/fcitx-gtk4'/build_id


def manifest(directory, inputs):
    module = directory/MODULE
    if not module.is_file() or module.is_symlink():
        raise ValueError('Missing regular Fcitx GTK4 module')
    return {'inputs': inputs, 'module_sha256': digest(module)}


def load():
    inputs = build_inputs()
    directory = destination(inputs)
    if json.loads((directory/'build.json').read_text()) != manifest(directory, inputs):
        raise ValueError('Fcitx GTK4 module differs from its build manifest')
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--write-manifest', type=Path)
    mode.add_argument('--check', action='store_true')
    args = parser.parse_args()
    inputs = build_inputs()
    if args.write_manifest:
        directory = args.write_manifest
        (directory/'build.json').write_text(json.dumps(manifest(directory, inputs), indent=2)+'\n')
    elif args.check:
        print(load())
    else:
        print(destination(inputs))


if __name__ == '__main__':
    main()
