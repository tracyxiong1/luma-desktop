"""Install the checked-in Luma skill without replacing anyone's local edits."""
import argparse
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile


SOURCE = Path(__file__).resolve().parents[1]/'skills/luma-desktop'
RECEIPT = '.luma-installed'


def inventory(root):
    files = {}
    if root.is_symlink() or not root.is_dir():
        raise ValueError('expected a regular skill directory')
    for path in root.rglob('*'):
        if path.is_symlink():
            raise ValueError('refusing a symlink inside the skill')
        if path.is_dir() or path == root/RECEIPT:
            continue
        if not path.is_file():
            raise ValueError('unexpected file type in skill')
        if '__pycache__' in path.parts and path.suffix == '.pyc':
            continue
        files[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def inspect(path, expected):
    if path.is_symlink():
        return 'unmanaged'
    if not path.exists():
        return 'absent'
    try:
        actual = inventory(path)
        receipt = json.loads((path/RECEIPT).read_text())
    except (OSError, ValueError):
        return 'unmanaged'
    if receipt != dict(skill='luma-desktop', files=actual):
        return 'modified'
    return 'current' if expected == actual else 'outdated'


def publish(staged, path, existing):
    # Both directories are siblings. Linux RENAME_EXCHANGE keeps the previous
    # version intact until the complete new directory is visible.
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(-100, os.fsencode(staged), -100, os.fsencode(path), 2 if existing else 1):
        raise OSError(ctypes.get_errno(), 'cannot atomically publish skill')


def install(operation, parent, source=SOURCE):
    expected = inventory(source)
    if not {'SKILL.md', 'scripts/client.py', 'agents/openai.yaml'} <= expected.keys():
        raise ValueError('incomplete source skill')
    path = parent/'luma-desktop'
    if operation == 'status':
        return inspect(path, expected)
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(parent, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        state = inspect(path, expected)
        if state == 'current':
            return state
        if state not in ('outdated', 'absent') or (state == 'outdated' and operation != 'update'):
            raise ValueError(f'skill is {state}, refusing replacement')
        with tempfile.TemporaryDirectory(dir=parent, prefix='.luma-desktop-') as temporary:
            staged = Path(temporary)/'skill'
            for name in expected:
                dest = staged/name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source/name, dest)
            (staged/RECEIPT).write_text(json.dumps(dict(skill='luma-desktop', files=expected), sort_keys=True))
            if inspect(staged, expected) != 'current' or inspect(path, expected) != state:
                raise ValueError('skill changed during installation')
            publish(staged, path, state == 'outdated')
        return 'installed' if state == 'absent' else 'updated'
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(prog='luma skill', description=__doc__, allow_abbrev=False)
    parser.add_argument('operation', choices=('path', 'status', 'install', 'update'))
    where = parser.add_mutually_exclusive_group()
    where.add_argument('--agent', choices=('codex', 'claude'), default='codex')
    where.add_argument('--dest', type=Path, help='parent of luma-desktop, e.g. /project/.agents/skills')
    args = parser.parse_args()
    if args.operation == 'path':
        print(SOURCE)
        return
    home = Path(os.environ.get('CODEX_HOME') or '~/.codex') if args.agent == 'codex' else Path('~/.claude')
    parent = (args.dest or home/'skills').expanduser().absolute()
    os.umask(0o077)
    try:
        result = install(args.operation, parent)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(dict(state=result, path=str(parent/'luma-desktop')), ensure_ascii=False))


if __name__ == '__main__':
    main()
