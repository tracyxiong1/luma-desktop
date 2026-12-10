"""Verify the complete Debian noVNC asset tree used by the stock capture viewer."""
import hashlib
import json
import os
from pathlib import Path
import stat


ROOT = Path(__file__).resolve().parents[1]
ASSETS = '.local/remote/usr/share/novnc'
LOCK = 'dependencies/novnc-assets.json'
PACKAGES = 'dependencies/remote-packages.sha256'


def fingerprint(directory):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('Missing Debian noVNC asset directory')
    digest = hashlib.sha256()
    count = 0
    for path in sorted(directory.rglob('*'), key=lambda path: path.relative_to(directory).as_posix()):
        mode = path.lstat().st_mode
        if stat.S_ISREG(mode):
            with path.open('rb') as handle:
                entry = ['file', hashlib.file_digest(handle, 'sha256').hexdigest()]
        elif stat.S_ISLNK(mode):
            entry = ['link', os.readlink(path)]
        elif stat.S_ISDIR(mode):
            entry = ['directory']
        else:
            raise ValueError(f'Unsupported Debian noVNC asset: {path}')
        relative = path.relative_to(directory).as_posix()
        digest.update(json.dumps([relative, entry], ensure_ascii=True).encode() + b'\n')
        count += 1
    return dict(entries=count, sha256=digest.hexdigest())


def verify(root=ROOT, *, lock_root=None):
    lock = json.loads(((lock_root or root)/LOCK).read_bytes())
    packages = {name: checksum for checksum, name in
                (line.split() for line in (root/PACKAGES).read_text().splitlines())}
    if packages.get(lock['package']) != lock['package_sha256']:
        raise ValueError('Debian noVNC package and asset locks disagree')
    assets = fingerprint(root/ASSETS)
    if assets != lock['assets']:
        raise ValueError('noVNC assets differ from the locked Debian package')
    return assets
