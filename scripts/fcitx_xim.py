"""Build identity of Luma's XIM frontend, separate from the Debian daemon."""
import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INPUTS = (
    'ime/xim.cpp',
    'ime/xim_text.h',
    'ime/lumaxim.conf',
    'dependencies/fcitx5/xim-build-packages.sha256',
    'dependencies/ime-backports-packages.sha256',
    'scripts/bootstrap-fcitx-backports.sh',
    'scripts/fcitx_xim.py',
)
MODULE = 'liblumaxim.so'


def digest(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Expected a regular file at {path}')
    return hashlib.sha256(path.read_bytes()).hexdigest()


def destination(root):
    sources = {name: digest(root/name) for name in INPUTS}
    revision = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()
    return root/'.local/fcitx-xim'/revision


def load(root=ROOT):
    target = destination(root)
    try:
        recorded = (target/'module.sha256').read_text().strip()
    except FileNotFoundError as error:
        raise ValueError('Run scripts/bootstrap-fcitx-backports.sh to prepare the XIM frontend') from error
    if (recorded != digest(target/MODULE)
            or digest(target/'addon/lumaxim.conf') != digest(root/'ime/lumaxim.conf')):
        raise ValueError('XIM frontend differs from its build manifest')
    return target


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    print(load() if parser.parse_args().check else destination(ROOT))
