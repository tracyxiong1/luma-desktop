"""Select the locked Fcitx classic UI module for the private XWayland IME."""
import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = 'libclassicui.so'
INPUTS = (
    'dependencies/fcitx5/source.sha256',
    'dependencies/fcitx5/build-packages.sha256',
    'dependencies/fcitx5/0001-finish-cairo-device-before-xcb-disconnect.patch',
    'dependencies/fcitx-gtk4/build-packages.sha256',
    'dependencies/gtk3/build-packages.sha256',
    'dependencies/ime-host-packages.tsv',
    'scripts/bootstrap-fcitx-classicui.sh',
    'scripts/fcitx_classicui_runtime.py',
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_inputs():
    return {name: digest(ROOT/name) for name in INPUTS}


def destination(inputs):
    build_id = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    return ROOT/'.local/fcitx-classicui'/build_id


def manifest(directory, inputs):
    module = directory/MODULE
    if not module.is_file() or module.is_symlink():
        raise ValueError('Missing regular Fcitx classic UI module')
    return {'inputs': inputs, 'module_sha256': digest(module)}


def load():
    inputs = build_inputs()
    directory = destination(inputs)
    try:
        recorded = json.loads((directory/'build.json').read_text())
    except FileNotFoundError as error:
        raise ValueError('Run scripts/bootstrap-fcitx-classicui.sh to build the private XIM module') from error
    if recorded != manifest(directory, inputs):
        raise ValueError('Fcitx classic UI differs from its build manifest')
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--write-manifest', type=Path)
    mode.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if args.write_manifest:
        report = manifest(args.write_manifest, build_inputs())
        (args.write_manifest/'build.json').write_text(json.dumps(report, indent=2)+'\n')
    elif args.check:
        print(load())
    else:
        print(destination(build_inputs()))


if __name__ == '__main__':
    main()
