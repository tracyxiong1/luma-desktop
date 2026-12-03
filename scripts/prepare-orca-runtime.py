#!/usr/bin/env python3
"""Prepare an opt-in Orca 43.1 compatibility runtime from a private Debian runtime."""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / 'dependencies/orca/43.1-guard-inactive-event-logs.patch'
PACKAGES = Path('usr/lib/python3/dist-packages')
ORCA = PACKAGES / 'orca'
MODULE = ORCA / 'event_manager.py'
STOCK_HASHES = {
    Path('usr/bin/orca'): 'd49f3d51a53688359d41b7d143ba3730d2e0ac8c032a3b72532c11f982011561',
    MODULE: '7285f888219df2236c1607975928099c7a94ac8b7a834fab5f46384570e6ff06',
}
PATCHED_HASH = '03653d2f4a81533ddf263eb90ec93a257df69968ca20b6f1ec9d39ae154a55c6'
LINKED_DIRECTORIES = (
    'etc', 'usr/bin', 'usr/share', 'usr/lib/x86_64-linux-gnu', 'usr/lib/speech-dispatcher-modules',
)


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def verify_output(output, base, links, directories):
    for path, children in directories.items():
        directory = output / path
        if (not directory.is_dir() or directory.is_symlink()
                or {child.name for child in directory.iterdir()} != children):
            raise ValueError(f'Conflicting runtime directory: {directory}')
    for path in links:
        target = output / path
        if not target.is_symlink() or target.readlink() != base / path:
            raise ValueError(f'Conflicting runtime link: {target}')
    patched = output / MODULE
    if patched.is_symlink() or not patched.is_file() or digest(patched) != PATCHED_HASH:
        raise ValueError(f'Conflicting Orca module: {patched}')


def prepare(base, output):
    for path, expected in STOCK_HASHES.items():
        if not (base / path).is_file() or digest(base / path) != expected:
            raise ValueError(f'Expected Debian Orca 43.1-1 source at {base / path}')

    links = [Path(path) for path in LINKED_DIRECTORIES]
    for path in links:
        if not (base / path).is_dir():
            raise ValueError(f'Missing Orca runtime directory: {base / path}')
    for path in ('usr/bin/speech-dispatcher', 'etc/speech-dispatcher/modules/espeak-ng.conf',
                 'usr/lib/speech-dispatcher-modules/sd_espeak-ng'):
        if not (base / path).is_file():
            raise ValueError(f'Missing Orca runtime file: {base / path}')
    links.extend(path.relative_to(base) for path in (base / PACKAGES).iterdir()
                 if path.name not in ('orca', '__pycache__'))
    links.extend(path.relative_to(base) for path in (base / ORCA).iterdir()
                 if path.name not in (MODULE.name, '__pycache__'))

    directories = defaultdict(set)
    for path in (*links, MODULE):
        while path != Path('.'):
            directories[path.parent].add(path.name)
            path = path.parent

    if output.exists() or output.is_symlink():
        verify_output(output, base, links, directories)
        return True

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.orca-runtime-', dir=output.parent) as temp:
        staged = Path(temp) / 'runtime'
        for directory in directories:
            (staged / directory).mkdir(parents=True, exist_ok=True)
        for path in links:
            (staged / path).symlink_to(base / path)
        shutil.copyfile(base / MODULE, staged / MODULE)
        patch = subprocess.run(
            ['patch', '--batch', '--forward', '--fuzz=0', '-p1', '-i', str(PATCH)],
            cwd=staged / PACKAGES, capture_output=True, text=True, check=False)
        if patch.returncode:
            raise ValueError(f'Could not apply Orca compatibility patch: {patch.stdout.strip()} {patch.stderr.strip()}')
        verify_output(staged, base, links, directories)
        if not output.exists() and not output.is_symlink():
            try:
                staged.rename(output)
                return False
            except OSError:
                if not output.exists() and not output.is_symlink():
                    raise
        verify_output(output, base, links, directories)
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', required=True, type=Path, help='private, extracted Debian Orca 43.1-1 runtime')
    parser.add_argument('--output', required=True, type=Path, help='destination for the compatibility runtime')
    args = parser.parse_args()
    try:
        base = args.base.expanduser().resolve(strict=True)
        requested = args.output.expanduser().absolute()
        output = requested.parent.resolve() / requested.name
        if output.is_relative_to(base):
            raise ValueError('Choose an output outside the base runtime')
        reused = prepare(base, output)
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')
    print(json.dumps(dict(base=str(base), runtime=str(output), version='43.1-1',
                          event_manager_sha256=PATCHED_HASH, reused=reused)))


if __name__ == '__main__':
    main()
