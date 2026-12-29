#!/usr/bin/env python3
"""Install pinned open fonts into a versioned project-only profile."""
import argparse
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

from font_profile import ROOT, CURRENT, file_info, source_lock, validate


def download(archive):
    for attempt in range(3):
        try:
            with urllib.request.urlopen(archive['url'], timeout=60) as response:
                # Keep the size limit and verify the bytes before populating the cache.
                return response.read(archive['bytes'] + 1)
        except urllib.error.HTTPError as error:
            error.close()
            if error.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
            print(f"Retrying {archive['id']} after HTTP {error.code}", flush=True)
            time.sleep(2 ** (attempt + 1))


def bootstrap(cache):
    lock, digest = source_lock()
    builds = ROOT / '.local/font-builds'
    builds.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    destination = builds / digest
    with (builds / '.bootstrap.lock').open('a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if not destination.exists():
            with tempfile.TemporaryDirectory(prefix='.staging-', dir=builds) as temporary:
                stage = Path(temporary) / 'profile'
                stage.mkdir()
                files = {}
                for archive in lock['archives']:
                    expected = {key: archive[key] for key in ('bytes', 'sha256')}
                    downloaded = cache / archive['sha256']
                    if not downloaded.exists():
                        fd, transfer = tempfile.mkstemp(prefix='.download-', dir=cache)
                        try:
                            with os.fdopen(fd, 'wb') as output:
                                output.write(download(archive))
                            if file_info(transfer) != expected:
                                raise ValueError('Downloaded font archive differs from lock: ' + archive['id'])
                            os.replace(transfer, downloaded)
                        finally:
                            if Path(transfer).exists():
                                Path(transfer).unlink()
                    if file_info(downloaded) != expected:
                        raise ValueError('Cached font archive differs from lock: ' + archive['id'])
                    if archive['kind'] == 'zip':
                        with zipfile.ZipFile(downloaded) as source:
                            payloads = {m['path']: source.read(m['member']) for m in archive['members']}
                    elif archive['kind'] == 'deb':
                        data = subprocess.check_output(['dpkg-deb', '--fsys-tarfile', str(downloaded)])
                        with tarfile.open(fileobj=io.BytesIO(data)) as source:
                            payloads = {m['path']: source.extractfile(m['member']).read() for m in archive['members']}
                    elif archive['kind'] == 'file':
                        payloads = {archive['members'][0]['path']: downloaded.read_bytes()}
                    else:
                        raise ValueError('Unknown font archive kind')
                    for member in archive['members']:
                        target = stage / member['path']
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(payloads[member['path']])
                        if file_info(target) != {key: member[key] for key in ('bytes', 'sha256')}:
                            raise ValueError('Font member differs from lock: ' + member['path'])
                        files[member['path']] = file_info(target)
                        target.chmod(0o444)
                (stage / 'profile.json').write_text(json.dumps(dict(schema='luma.font-profile.v1',
                    lock_sha256=digest, files=files), indent=2) + '\n')
                validate(stage)
                stage.rename(destination)
        result = validate(destination)
        if os.path.lexists(CURRENT) and not CURRENT.is_symlink():
            raise ValueError('Refusing to replace a non-symlink font selection')
        if not CURRENT.is_symlink() or CURRENT.resolve() != destination:
            temporary_link = builds / ('.selection-' + str(os.getpid()))
            try:
                temporary_link.symlink_to(destination)
                os.replace(temporary_link, CURRENT)
            finally:
                temporary_link.unlink(missing_ok=True)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache', type=Path, default=ROOT / '.local/downloads/fonts')
    args = parser.parse_args()
    print(json.dumps(bootstrap(args.cache), indent=2))
