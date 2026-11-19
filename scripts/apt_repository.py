#!/usr/bin/env python3
"""Publish a signed, immutable APT repository for Luma Debian packages."""
import argparse
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


def file_digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def apt_index(root, operation, target):
    staging = target.with_name('.index-' + target.name)
    with staging.open('wb') as stream:
        subprocess.run(['/usr/bin/apt-ftparchive', '-o', 'APT::FTPArchive::Release::Origin=Luma Desktop',
                        '-o', 'APT::FTPArchive::Release::Label=Luma Desktop', operation,
                        'pool' if operation == 'packages' else '.'],
                       cwd=root, stdout=stream, check=True)
    staging.rename(target)


def packages_to_pool(root, archives):
    pool = root/'pool'
    pool.mkdir()
    entries = {}
    for source in archives:
        if not source.is_file():
            raise ValueError(f'Use a regular Debian package file: {source}')
        # Inspect and index only a private copy, even if the caller replaces
        # an archive while this repository is being built.
        work = root/'.input.deb'
        shutil.copyfile(source, work)
        fields = subprocess.check_output(
            ['/usr/bin/dpkg-deb', '-f', str(work), 'Package', 'Version', 'Architecture'], text=True)
        metadata = dict(line.split(': ', 1) for line in fields.splitlines())
        name, version, arch = (metadata[key] for key in ('Package', 'Version', 'Architecture'))
        if (not re.fullmatch(r'luma-desktop-(?:launcher|release-[a-z0-9][a-z0-9.-]*)', name)
                or not re.fullmatch(r'[a-z0-9][a-z0-9-]*', arch)):
            raise ValueError(f'Unexpected Luma package identity: {name} ({arch})')
        identity = name, version, arch
        if identity in entries:
            raise ValueError(f'Duplicate APT package identity: {name} {version} {arch}')
        digest = file_digest(work)
        target = pool/f'{name}-{digest}.deb'
        work.rename(target)
        target.chmod(0o644)
        entries[identity] = dict(package=name, version=version, architecture=arch,
                                 sha256=digest, filename=str(target.relative_to(root)))
    return list(entries.values())


def sign(root, fingerprint, home):
    gpg = ['/usr/bin/gpg', '--no-options', '--batch', '--no-tty']
    if home is not None:
        gpg += ['--homedir', str(home.expanduser().resolve(strict=True))]
    common = [*gpg, '--local-user', fingerprint, '--digest-algo', 'SHA256']
    for action, output in [('--clearsign', 'InRelease'), ('--detach-sign', 'Release.gpg')]:
        subprocess.run([*common, '--armor', '--output', output, action, 'Release'], cwd=root, check=True)
    key = root/'luma-archive-keyring.gpg'
    with key.open('wb') as stream:
        subprocess.run([*gpg, '--export', fingerprint], stdout=stream, check=True)
    if not key.stat().st_size:
        raise RuntimeError('GnuPG did not export a public key for the requested fingerprint')
    subprocess.run(['/usr/bin/gpgv', '--keyring', str(key), str(root/'InRelease')], check=True)


def publish(output, fingerprint, home, archives):
    if not re.fullmatch(r'(?:[0-9A-F]{40}|[0-9A-F]{64})', fingerprint):
        raise ValueError('Use the full uppercase fingerprint of the repository signing key')
    output = output.expanduser().absolute()
    if os.path.lexists(output):
        raise FileExistsError(f'Repository already exists: {output}')
    with tempfile.TemporaryDirectory(prefix='.apt-', dir=output.parent) as temporary:
        root = Path(temporary)
        entries = packages_to_pool(root, archives)
        apt_index(root, 'packages', root/'Packages')
        with (root/'Packages').open('rb') as original, (root/'Packages.gz').open('wb') as compressed:
            with gzip.GzipFile(filename='', fileobj=compressed, mode='wb', mtime=0) as archive:
                shutil.copyfileobj(original, archive)
        apt_index(root, 'release', root/'Release')
        sign(root, fingerprint, home)
        root.chmod(0o755)
        for directory, _, names in os.walk(root, topdown=False):
            for name in names:
                with (Path(directory)/name).open('rb') as stream:
                    os.fsync(stream.fileno())
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        parent = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            fcntl.flock(parent, fcntl.LOCK_EX)
            if os.path.lexists(output):
                raise FileExistsError(f'Repository already exists: {output}')
            root.rename(output)
            os.fsync(parent)
        finally:
            os.close(parent)
    return dict(repository=str(output), signing_key=fingerprint,
                keyring=str(output/'luma-archive-keyring.gpg'), packages=entries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--signing-key', required=True)
    parser.add_argument('--gpg-home', type=Path)
    parser.add_argument('archives', nargs='+', type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(publish(args.output, args.signing_key, args.gpg_home,
                                 [path.expanduser().resolve(strict=True) for path in args.archives]), indent=2))
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
