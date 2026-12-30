"""Identify the Qt 5 text-input-v3 client for Luma’s Fcitx session."""
import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INPUTS = (
    'dependencies/fcitx5/qt5-build-packages.sha256',
    'ime/qt5_input.cpp',
    'ime/qt5_input.json',
    'ime/qt5_text.h',
    'scripts/build-fcitx-qt5.sh',
    'scripts/fcitx_qt5.py',
)
MODULE = 'platforminputcontexts/liblumaqt5input.so'


def digest(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Expected a regular file at {path}')
    return hashlib.sha256(path.read_bytes()).hexdigest()


def destination(root):
    sources = {name: digest(root/name) for name in INPUTS}
    revision = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()
    return root/'.local/fcitx-qt5'/revision


def load(root=ROOT):
    target = destination(root)
    try:
        recorded = (target/'module.sha256').read_text().strip()
    except FileNotFoundError as error:
        raise ValueError('Run scripts/bootstrap-fcitx-backports.sh to prepare the Qt 5 frontend') from error
    if (target.is_symlink() or (target/MODULE).parent.is_symlink()
            or recorded != digest(target/MODULE)):
        raise ValueError('Qt 5 frontend differs from its build manifest')
    return target


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    print(load() if parser.parse_args().check else destination(ROOT))
