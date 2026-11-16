"""Locked, process-local font assets; no host fontconfig changes."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / 'dependencies/fonts/source.json'
CURRENT = ROOT / '.local/fonts-current'


def file_info(path):
    with Path(path).open('rb') as source:
        return dict(bytes=Path(path).stat().st_size,
                    sha256=hashlib.file_digest(source, 'sha256').hexdigest())


def source_lock():
    raw = LOCK.read_bytes()
    lock = json.loads(raw)
    if lock['schema'] != 'luma.fonts.v1':
        raise ValueError('Unsupported font source lock')
    seen = set()
    for archive in lock['archives']:
        for member in archive['members']:
            path = Path(member['path'])
            if path.is_absolute() or '..' in path.parts or str(path) in seen:
                raise ValueError('Invalid font asset path')
            seen.add(str(path))
    return lock, hashlib.sha256(raw).hexdigest()


def validate(directory):
    directory = Path(directory).resolve(strict=True)
    lock, digest = source_lock()
    files = {}
    for archive in lock['archives']:
        for member in archive['members']:
            path = directory / member['path']
            if path.is_symlink() or not path.resolve().is_relative_to(directory):
                raise ValueError('Font assets must be regular profile files')
            actual = file_info(path)
            if actual != {key: member[key] for key in ('bytes', 'sha256')}:
                raise ValueError('Font asset differs from lock: ' + member['path'])
            files[member['path']] = actual
    manifest = json.loads((directory / 'profile.json').read_text())
    if manifest != dict(schema='luma.font-profile.v1', lock_sha256=digest, files=files):
        raise ValueError('Font profile differs from lock')
    return dict(directory=str(directory), **manifest)
