"""Select the Fcitx GTK frontends built from the current dependency lock."""
import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = Path('4.0.0/immodules/libim-fcitx5.so')
GTK3_MODULE = Path('3.0.0/immodules/im-fcitx5.so')
GTK3_REGISTRY = Path('/usr/lib/x86_64-linux-gnu/gtk-3.0/3.0.0/immodules.cache')
INPUTS = (
    'dependencies/fcitx-gtk4/source.sha256',
    'dependencies/fcitx-gtk4/build-packages.sha256',
    'dependencies/fcitx-gtk4/0001-discard-x11-preedit-on-focus-out.patch',
    'dependencies/fcitx-gtk4/0002-discard-gtk3-x11-preedit-on-focus-out.patch',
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
    hashes = {}
    for module, key in ((MODULE, 'module_sha256'), (GTK3_MODULE, 'gtk3_module_sha256')):
        path = directory/module
        if not path.is_file() or path.is_symlink():
            raise ValueError(f'Missing regular Fcitx GTK module {module}')
        hashes[key] = digest(path)
    return {'inputs': inputs, **hashes}


def load():
    inputs = build_inputs()
    directory = destination(inputs)
    if json.loads((directory/'build.json').read_text()) != manifest(directory, inputs):
        raise ValueError('Fcitx GTK modules differ from their build manifest')
    return directory


def use_gtk3_module(environment, directory, cache):
    if environment.get('GTK_IM_MODULE_FILE') or not GTK3_REGISTRY.is_file():
        return
    contexts = ('"fcitx" ', '"fcitx5" ')
    blocks = [block for block in GTK3_REGISTRY.read_text().strip().split('\n\n')
              if not any(line.startswith(contexts) for line in block.splitlines())]
    plugin = json.dumps(str(directory/GTK3_MODULE), ensure_ascii=False)
    blocks.append(plugin + '\n' + '\n'.join(
        f'"{name}" "Fcitx5 (Flexible Input Method Framework5)" "fcitx5" "/usr/locale" "ja:ko:zh:*"'
        for name in ('fcitx', 'fcitx5')))
    cache.write_text('\n\n'.join(blocks) + '\n\n')
    environment['GTK_IM_MODULE_FILE'] = str(cache)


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
