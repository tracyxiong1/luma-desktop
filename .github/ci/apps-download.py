"""Fetch only this shard's verified vendor packages. Never install them on the runner."""
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile


def download(name, expected, url, folder):
    with tempfile.TemporaryDirectory(dir=folder) as work:
        archive = Path(work) / 'download.deb'
        subprocess.run(['curl', '-fsSL', '--proto', '=https', '--retry', '3', '--retry-all-errors',
                        '--connect-timeout', '20', '--max-time', '720', '--retry-max-time', '120',
                        '--max-filesize', '800000000', '-o', archive, url], check=True)
        with archive.open('rb') as data:
            if hashlib.file_digest(data, 'sha256').hexdigest() != expected:
                raise ValueError('Unexpected vendor archive')
        if subprocess.check_output(['dpkg-deb', '-f', archive, 'Package'], text=True).strip() != name:
            raise ValueError('Unexpected package name')
        archive.replace(folder / (name + '.deb'))


def main(folder):
    packages = set(sys.stdin.read().splitlines())
    vendors = Path(__file__).with_name('apps-vendors.txt').read_text().splitlines()
    missing = []
    for line in vendors:
        name, digest, url = line.split()
        if name not in packages:
            continue
        packages.remove(name)
        try:
            download(name, digest, url, folder)
        except Exception as exc:
            # Continue testing other apps, but keep missing binaries red.
            print(f'::warning::Cannot prepare {name} ({type(exc).__name__})', flush=True)
            missing.append(name)
        else:
            print(f'Verified {name} {digest}', flush=True)
    (folder / 'unavailable').write_text(''.join(name + '\n' for name in missing))
    (folder / 'packages').write_text(''.join(name + '\n' for name in sorted(packages)))


if __name__ == '__main__':
    main(Path(sys.argv[1]))
