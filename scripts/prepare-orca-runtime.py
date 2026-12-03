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
PATCHES = (
    ROOT / 'dependencies/orca/43.1-guard-inactive-event-logs.patch',
    ROOT / 'dependencies/orca/43.1-guard-inactive-key-logs.patch',
    ROOT / 'dependencies/orca/43.1-guard-inactive-dispatch-logs.patch',
    ROOT / 'dependencies/orca/43.1-serialize-focus-speech-and-shutdown.patch',
)
PACKAGES = Path('usr/lib/python3/dist-packages')
ORCA = PACKAGES / 'orca'
EVENT_MANAGER = ORCA / 'event_manager.py'
INPUT_EVENT = ORCA / 'input_event.py'
DEFAULT_SCRIPT = ORCA / 'scripts/default.py'
QT_SCRIPT = ORCA / 'scripts/toolkits/Qt/script.py'
ORCA_MAIN = ORCA / 'orca.py'
STOCK_HASHES = {
    Path('usr/bin/orca'): 'd49f3d51a53688359d41b7d143ba3730d2e0ac8c032a3b72532c11f982011561',
    EVENT_MANAGER: '7285f888219df2236c1607975928099c7a94ac8b7a834fab5f46384570e6ff06',
    INPUT_EVENT: 'eb02d1feac8ec108a654e3a686b42b5c563b9d2559984eb6d4bf76bf62cb7f01',
    DEFAULT_SCRIPT: '69eb01e1813f0c1b3a92baca11829ca402a8bdd232a458ab3551c887254cdac7',
    QT_SCRIPT: '3788ebb85b7f37cac127b944cd5d583e1c224fdd960e664104a9161b5e6f8f08',
    ORCA_MAIN: 'b1f318ceeaeb044afec19552e8caa72a5682dfa37797e68a547f5b36488f27f9',
}
PATCHED_HASHES = {
    EVENT_MANAGER: 'b0ace5f13dd7bf6b965e21b80aa0fa772ff1b099e7eda2ae362eb15e25f167ba',
    INPUT_EVENT: 'd13223a867f8ca03802162f89430efb6b35acee71e19bfb1308b3f6d380c1852',
    DEFAULT_SCRIPT: 'abd56f86b3c89c4589cd62ec6896b9a55a8a8886a9e910dbf46f788599cd3138',
    QT_SCRIPT: '92c4e49b580cb844d015c01ca669c210678288cbb7c3f3e85f74baca25ec23d4',
    ORCA_MAIN: '3fcd0ef047ad5ba1961bd833ac31cc2632cb72be4c55ce58b31464d2b7111dde',
}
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
    for path, expected in PATCHED_HASHES.items():
        patched = output / path
        if patched.is_symlink() or not patched.is_file() or digest(patched) != expected:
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
    # Expand the ancestors of patched modules and link untouched subtrees.
    module_dirs = {parent for path in PATCHED_HASHES for parent in path.parents
                   if parent.is_relative_to(PACKAGES)}
    for parent in sorted(module_dirs):
        for source in (base / parent).iterdir():
            path = parent / source.name
            if path.name != '__pycache__' and path not in module_dirs and path not in PATCHED_HASHES:
                links.append(path)

    directories = defaultdict(set)
    for path in (*links, *PATCHED_HASHES):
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
        for path in PATCHED_HASHES:
            shutil.copyfile(base / path, staged / path)
        for path in PATCHES:
            patch = subprocess.run(
                ['patch', '--batch', '--forward', '--fuzz=0', '-p1', '-i', str(path)],
                cwd=staged / PACKAGES, capture_output=True, text=True, check=False)
            if patch.returncode:
                raise ValueError(f'Could not apply {path.name}: {patch.stdout.strip()} {patch.stderr.strip()}')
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
                          event_manager_sha256=PATCHED_HASHES[EVENT_MANAGER],
                          input_event_sha256=PATCHED_HASHES[INPUT_EVENT],
                          patched_modules={str(path.relative_to(ORCA)): sha for path, sha in PATCHED_HASHES.items()},
                          reused=reused)))


if __name__ == '__main__':
    main()
