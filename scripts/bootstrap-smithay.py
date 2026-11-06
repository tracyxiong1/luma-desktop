#!/usr/bin/env python3
"""Prepare a checksum-pinned, patched Smithay without touching Cargo's cache."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / '.local'
DESTINATION = LOCAL / 'smithay-patched'
MANIFEST = '.luma-source.json'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def files(directory):
    return {str(p.relative_to(directory)): digest(p) for p in sorted(directory.rglob('*'))
            if p.is_file() and p.name != MANIFEST}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true', help='verify prepared source without modifying it')
    args = parser.parse_args()
    source = json.loads((ROOT / 'dependencies/smithay/source.json').read_text())
    for patch in source['patches']:
        if digest(ROOT / patch['path']) != patch['sha256']:
            raise SystemExit('Smithay patch differs from its locked SHA-256: ' + patch['path'])
    LOCAL.mkdir(exist_ok=True)
    with (LOCAL / 'bootstrap-smithay.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if DESTINATION.exists():
            manifest = DESTINATION / MANIFEST
            if not manifest.exists():
                raise SystemExit('Unmanaged Smithay source exists; preserve it before bootstrapping')
            old = json.loads(manifest.read_text())
            if old['files'] != files(DESTINATION):
                raise SystemExit('Prepared Smithay has local changes; refusing to overwrite them')
            if old['source'] == source:
                print('Smithay source and patch hashes verified')
                return
        if args.check:
            raise SystemExit('Smithay source is missing or stale; run scripts/bootstrap-smithay.py')
        archive = LOCAL / 'downloads' / source['archive']
        archive.parent.mkdir(exist_ok=True)
        if not archive.exists() or digest(archive) != source['sha256']:
            with tempfile.TemporaryDirectory(prefix='smithay-download-', dir=LOCAL) as tmp:
                downloaded = Path(tmp) / source['archive']
                cached = next((p for p in (LOCAL / 'cargo/registry/cache').glob('*/' + source['archive'])
                               if digest(p) == source['sha256']), None)
                if cached:
                    shutil.copyfile(cached, downloaded)
                else:
                    with urllib.request.urlopen(source['url'], timeout=60) as response, downloaded.open('wb') as output:
                        shutil.copyfileobj(response, output)
                if digest(downloaded) != source['sha256']:
                    raise SystemExit('Smithay source archive SHA-256 mismatch')
                os.replace(downloaded, archive)
        with tempfile.TemporaryDirectory(prefix='smithay-prepare-', dir=LOCAL) as tmp:
            with tarfile.open(archive) as tar:
                members = tar.getmembers()
                if len(members) > 2000 or sum(m.size for m in members) > 10 * 1024 * 1024:
                    raise SystemExit('Smithay source exceeds the extraction limit')
                for member in members:
                    path = Path(member.name)
                    if path.is_absolute() or '..' in path.parts or path.parts[0] != 'smithay-0.7.0' or not (member.isfile() or member.isdir()):
                        raise SystemExit('Unexpected Smithay archive member: ' + member.name)
                tar.extractall(tmp)
            prepared = Path(tmp) / 'smithay-0.7.0'
            for patch in source['patches']:
                subprocess.run(['patch', '--batch', '--forward', '--fuzz=0', '-p1', '-i',
                                str(ROOT / patch['path'])], cwd=prepared, check=True)
            (prepared / MANIFEST).write_text(json.dumps({'source': source, 'files': files(prepared)}, indent=2) + '\n')
            backup = Path(tmp) / 'previous'
            if DESTINATION.exists():
                os.replace(DESTINATION, backup)
            try:
                os.replace(prepared, DESTINATION)
            except BaseException:
                if backup.exists():
                    os.replace(backup, DESTINATION)
                raise
            print('Prepared Smithay ' + source['version'] + ' with locked Luma patches')


if __name__ == '__main__':
    main()
