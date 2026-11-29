"""Transfer sealed desktop bundles without extracting through archive links."""
from contextlib import contextmanager
import errno
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import tarfile
import tempfile


@contextmanager
def export_target(output):
    directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fd = None
        if hasattr(os, 'O_TMPFILE') and Path('/proc/self/fd').is_dir():
            try:
                fd = os.open('.', os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC, 0o600, dir_fd=directory)
            except OSError as error:
                if error.errno not in (errno.EOPNOTSUPP, errno.EISDIR, errno.EINVAL, errno.ENOENT, errno.ENOSYS):
                    raise
        if fd is None:
            with tempfile.NamedTemporaryFile(prefix='.bundle-', dir=output.parent) as stream:
                yield stream, stream.name, directory
        else:
            with os.fdopen(fd, 'w+b') as stream:
                yield stream, f'/proc/self/fd/{fd}', directory
    finally:
        os.close(directory)


def pack(directory, stream):
    with tarfile.open(fileobj=stream, mode='w:gz', compresslevel=1, dereference=False) as archive:
        for path in sorted(directory.rglob('*')):
            relative = path.relative_to(directory)
            member = archive.gettarinfo(str(path), arcname=str(relative))
            if member.issym():
                check_link(directory, relative, Path(member.linkname))
            if member.islnk():
                # Archive each file independently even when the producer
                # filesystem deduplicated it with a hard link.
                member.type, member.linkname, member.size = tarfile.REGTYPE, '', path.stat().st_size
            if member.isfile():
                with path.open('rb') as content:
                    archive.addfile(member, content)
            else:
                archive.addfile(member)


def host_runtime_link(target):
    return bool(re.fullmatch(r'/usr/bin/python3(?:\.\d+)?', str(target)) or
                re.fullmatch(r'/(?:usr/)?lib(?:64)?/(?:[^/]+/)*lib[^/]+\.so(?:\.[^/]+)?', str(target)))


def check_link(directory, path, target):
    if target.is_absolute():
        if '..' in target.parts or not host_runtime_link(target) or not host_runtime_link(target.resolve()):
            raise ValueError(f'Bundle link points outside the allowed host runtime: {path}')
    else:
        lexical = Path(os.path.normpath(path.parent/target))
        if lexical == Path('..') or '..' in lexical.parts:
            raise ValueError(f'Bundle link escapes its directory: {path}')
        resolved = (directory/path.parent/target).resolve()
        if not resolved.is_relative_to(directory) and not host_runtime_link(resolved):
            raise ValueError(f'Bundle link resolves outside its directory: {path}')


def unpack_members(archive, directory):
    entries = {Path('.'): 'directory'}
    links = {}
    directories = []
    for member in archive:
        name = Path(member.name)
        if (name.is_absolute() or '..' in name.parts or name in entries
                or entries.get(name.parent) != 'directory'):
            raise ValueError(f'Unsafe, duplicate or out-of-order bundle entry: {member.name}')
        path = directory/name
        if member.issym():
            entries[name] = 'link'
            links[name] = member.linkname
            continue
        if member.mode & 0o7222:
            raise ValueError(f'Bundle entry has an unsealed mode: {name}')
        if member.isdir():
            path.mkdir(mode=0o700)
            directories.append((path, member.mode))
            entries[name] = 'directory'
        elif member.isfile() and not member.issparse():
            with archive.extractfile(member) as source, path.open('xb') as output:
                shutil.copyfileobj(source, output)
                output.flush()
                os.fchmod(output.fileno(), member.mode)
                os.fsync(output.fileno())
            entries[name] = 'file'
        else:
            raise ValueError(f'Unsupported bundle archive entry: {name}')

    # Nothing in the archive is opened through a link while materializing files.
    for name, target in links.items():
        (directory/name).symlink_to(target)
    for name, target in links.items():
        check_link(directory, name, Path(target))
    for path, mode in reversed(directories):
        path.chmod(mode)


def archive_checksum(checksum):
    if not re.fullmatch(r'[0-9a-f]{64}', checksum):
        raise ValueError('Expected a lowercase archive SHA-256')


@contextmanager
def open_archive(source):
    fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as compressed:
        if not stat.S_ISREG(os.fstat(compressed.fileno()).st_mode):
            raise ValueError('Use a regular bundle archive file')
        yield compressed


def verify_archive(source, checksum):
    archive_checksum(checksum)
    with open_archive(source) as compressed:
        if hashlib.file_digest(compressed, 'sha256').hexdigest() != checksum:
            raise ValueError('Bundle archive SHA-256 mismatch')


def unpack(source, checksum, directory):
    archive_checksum(checksum)
    # Check exactly the bytes subsequently passed to the decompressor,
    # even if another process changes the supplied file during the copy.
    with open_archive(source) as compressed, tempfile.TemporaryFile(dir=directory) as verified:
        digest = hashlib.sha256()
        while block := compressed.read(1024 * 1024):
            verified.write(block)
            digest.update(block)
        if digest.hexdigest() != checksum:
            raise ValueError('Bundle archive SHA-256 mismatch')
        verified.seek(0)
        with tarfile.open(fileobj=verified, mode='r|gz') as archive:
            unpack_members(archive, directory)
