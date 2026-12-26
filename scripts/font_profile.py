"""Locked, process-local font assets; no host fontconfig changes."""
from contextlib import contextmanager, suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / 'dependencies/fonts/source.json'
CURRENT = ROOT / '.local/fonts-current'
VERIFIED_FONTS_FD_ENV = 'LUMA_SHELL_VERIFIED_FONTS_FD'
FILES_FONTS_ENV = 'LUMA_FILES_VERIFIED_FONTS'
_PROFILE_SEALS = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
_MAX_PROFILE_RECORD = 64 * 1024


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


def _locked_profile(directory):
    lock, digest = source_lock()
    files = {member['path']: {key: member[key] for key in ('bytes', 'sha256')}
             for archive in lock['archives'] for member in archive['members']}
    manifest = json.loads((directory / 'profile.json').read_text())
    if manifest != dict(schema='luma.font-profile.v1', lock_sha256=digest, files=files):
        raise ValueError('Font profile differs from lock')
    return dict(directory=str(directory), **manifest)


def _asset_paths(directory, files):
    paths = {}
    for name in files:
        path = directory / name
        if path.is_symlink() or not path.resolve().is_relative_to(directory):
            raise ValueError('Font assets must be regular profile files')
        paths[name] = path
    return paths


def _file_identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _profile_identities(directory, paths):
    return {str(path): _file_identity(path)
            for path in (LOCK, directory / 'profile.json', *paths.values())}


def validate(directory, verified=None):
    directory = Path(directory).resolve(strict=True)
    profile = _locked_profile(directory)
    paths = _asset_paths(directory, profile['files'])
    if verified is not None and verified == dict(profile=profile, identities=_profile_identities(directory, paths)):
        return profile
    for name, path in paths.items():
        if file_info(path) != profile['files'][name]:
            raise ValueError('Font asset differs from lock: ' + name)
    return profile


def prepare_verified_profile(directory, *, session_stamp):
    """Keep immutable validated bytes for the lifetime of one session generation."""
    directory = Path(directory).resolve(strict=True)
    profile = _locked_profile(directory)
    paths = _asset_paths(directory, profile['files'])
    before = _profile_identities(directory, paths)
    # A same-size rewrite can keep both ctime and a restored mtime in one
    # filesystem clock tick. Only reuse files which predate this session's
    # observation on the same filesystem. Otherwise each client hashes them.
    if any(device != session_stamp.st_dev or changed_ns >= session_stamp.st_ctime_ns
           for device, *_, changed_ns in before.values()):
        return None
    if validate(directory) != profile or _profile_identities(directory, paths) != before:
        return None
    record = json.dumps(dict(profile=profile, identities=before)).encode()
    return record if len(record) <= _MAX_PROFILE_RECORD else None


def _seal_profile(record, files_environment):
    fd = os.memfd_create('luma-verified-fonts', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        if fd < 3 or os.write(fd, record) != len(record):
            raise OSError('Incomplete verified font profile')
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, _PROFILE_SEALS)
        if files_environment is not None:
            files_environment[FILES_FONTS_ENV] = files_profile_hint(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def verified_profile_fd(record, *, files_environment=None):
    """Own a single launch descriptor. Setup failures fall back to full hashing."""
    fd = None
    if files_environment is not None:
        files_environment.pop(FILES_FONTS_ENV, None)
    try:
        if record is not None:
            with suppress(OSError):
                fd = _seal_profile(record, files_environment)
        yield fd
    finally:
        if fd is not None:
            if files_environment is not None:
                files_environment.pop(FILES_FONTS_ENV, None)
            os.close(fd)


def files_profile_hint(fd):
    info = os.fstat(fd)
    return f'{fd}:{info.st_dev}:{info.st_ino}'


def read_verified_profile(fd):
    """Read and close an inherited profile record, falling back on invalid input."""
    try:
        size = os.fstat(fd).st_size
        if not 0 < size <= _MAX_PROFILE_RECORD:
            return None
        seals = fcntl.fcntl(fd, fcntl.F_GET_SEALS)
        if seals & _PROFILE_SEALS != _PROFILE_SEALS:
            return None
        return json.loads(os.pread(fd, size, 0))
    except (OSError, ValueError, OverflowError, RecursionError):
        return None
    finally:
        with suppress(OSError, OverflowError):
            os.close(fd)


def take_files_profile():
    """Consume only the descriptor inherited by a managed Files launch."""
    value = os.environ.pop(FILES_FONTS_ENV, None)
    if not value or not os.environ.get('LUMA_APPLICATION_INSTANCE'):
        return None
    try:
        fd, device, inode = map(int, value.split(':'))
        if fd > 2 and os.get_inheritable(fd):
            # A stale environment value must not close an unrelated descriptor.
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == (device, inode):
                return read_verified_profile(fd)
    except (OSError, ValueError, OverflowError):
        pass
    return None
