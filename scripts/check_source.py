#!/usr/bin/env python3
"""Check the public source inventory and the paths reachable from HEAD."""
import argparse
import hashlib
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = 'dependencies/source-materials.sha256'
MEDIA = {'.png', '.jpg', '.jpeg', '.svg', '.webp', '.gif', '.ico', '.pdf',
         '.ttf', '.otf', '.woff', '.woff2', '.mp3', '.wav', '.mp4', '.webm'}
LOCAL = ('.local/', 'target/', 'build/', 'dist/', '.venv/', 'docs/verification/',
         'docs/progress/', 'docs/tasks/', 'docs/research/')
REQUIRED = {'LICENSE', 'THIRD_PARTY.md', 'docs/assets.md', 'dependencies/fonts/source.json',
            'licenses/Smithay-MIT.txt', 'licenses/Smithay-Client-Toolkit-MIT.txt'}


def git(root, *args):
    return subprocess.check_output(['git', *args], cwd=root)


def private_path(name):
    leaf = name.rsplit('/', 1)[-1]
    return (name.startswith(LOCAL) or name in {'HANDOFF.md', 'AGENTS.md'}
            or leaf in {'.env', 'remote-url'} or (leaf.startswith('.env.') and leaf != '.env.example'))


def materials(root, names):
    for name in sorted(names):
        path = root / name
        if (name in {'LICENSE', 'dependencies/fonts/source.json'}
                or name.startswith(('licenses/', 'protocols/')) or path.suffix.lower() in MEDIA):
            if path.is_symlink() or not path.is_file():
                raise ValueError(f'Expected a regular file at {name}')
            yield f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {name}\n'


def check(root, names):
    # A later deletion does not remove the earlier file from a clone. Include
    # the individual parents of merges and treat renames as additions.
    if git(root, 'rev-parse', '--is-shallow-repository').strip() == b'true':
        yield 'Full history required. Use a complete clone for the source check.'
        return
    paths = git(root, 'log', '--root', '-m', '--full-history', '--no-renames',
                '--diff-filter=A', '--format=', '--name-only', '-z', 'HEAD')
    for name in sorted(names.union(paths.decode().split('\0'))):
        if private_path(name):
            yield f'Local path in the index or history: {name}'
    for name in sorted((REQUIRED | {MANIFEST}) - names):
        yield f'Missing source distribution file: {name}'
    if MANIFEST in names:
        actual = (root / MANIFEST).read_text().splitlines(keepends=True)
        expected = list(materials(root, names))
        if actual != expected:
            yield f'Review sources and licenses, then update {MANIFEST}'
            for entry in sorted(set(expected).symmetric_difference(actual)):
                yield entry.rstrip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--list-materials', action='store_true', help='print checksums for review')
    args = parser.parse_args()
    names = set(git(ROOT, 'ls-files', '-z').decode().split('\0')) - {''}
    if args.list_materials:
        sys.stdout.writelines(materials(ROOT, names))
        return
    problems = list(check(ROOT, names))
    if problems:
        raise SystemExit('\n'.join(problems))
    print('Source inventory matches. No reserved local paths in the index or HEAD history.')


if __name__ == '__main__':
    main()
