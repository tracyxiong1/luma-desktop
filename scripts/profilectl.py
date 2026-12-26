#!/usr/bin/env python3
"""Create an offline configuration checkpoint that Luma can launch directly."""
import argparse
from contextlib import closing, ExitStack
import ctypes
import os
from pathlib import Path
import shutil
import stat
import tempfile

from session_profile import DIRECTORY_FLAGS, PROFILE_DIRS, SessionProfile


FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
RENAME_NOREPLACE = 1


def identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def open_entry(stack, name, flags, directory, mode=0o600):
    fd = os.open(name, flags, mode, dir_fd=directory)
    stack.callback(os.close, fd)
    return fd


def verify_source(fd, expected, path):
    if identity(os.fstat(fd)) != identity(expected):
        raise RuntimeError(f'Settings changed during the checkpoint: {path}')


def copy_file(source, destination, name, expected, path):
    with ExitStack() as stack:
        original = open_entry(stack, name, FILE_FLAGS, source)
        verify_source(original, expected, path)
        copy = open_entry(stack, name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, destination)
        reader = stack.enter_context(os.fdopen(original, 'rb', closefd=False))
        writer = stack.enter_context(os.fdopen(copy, 'wb', closefd=False))
        shutil.copyfileobj(reader, writer, length=1024 * 1024)
        writer.flush()
        verify_source(original, expected, path)
        os.fchmod(copy, expected.st_mode & 0o777)
        os.utime(copy, ns=(expected.st_atime_ns, expected.st_mtime_ns))
        os.fsync(copy)


def copy_config(source, destination, path):
    expected = os.fstat(source)
    for name in sorted(os.listdir(source)):
        entry = os.stat(name, dir_fd=source, follow_symlinks=False)
        child_path = path/name
        if entry.st_uid != os.getuid():
            raise RuntimeError(f'Settings entry must belong to the profile owner: {child_path}')
        if stat.S_ISREG(entry.st_mode):
            copy_file(source, destination, name, entry, child_path)
        elif stat.S_ISDIR(entry.st_mode):
            os.mkdir(name, 0o700, dir_fd=destination)
            with ExitStack() as stack:
                original = open_entry(stack, name, DIRECTORY_FLAGS, source)
                verify_source(original, entry, child_path)
                copy = open_entry(stack, name, DIRECTORY_FLAGS, destination)
                copy_config(original, copy, child_path)
        else:
            raise RuntimeError(f'Settings entry is neither a regular file nor a directory: {child_path}')
    verify_source(source, expected, path)
    os.fchmod(destination, expected.st_mode & 0o777)
    os.utime(destination, ns=(expected.st_atime_ns, expected.st_mtime_ns))
    os.fsync(destination)


def publish(directory, staged, destination):
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(directory, os.fsencode(staged), directory, os.fsencode(destination), RENAME_NOREPLACE):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)
    try:
        os.fsync(directory)
    except OSError as error:
        raise RuntimeError(f'Checkpoint was published as {destination}, but its directory could not be synced') from error


def checkpoint(source_path, destination_path):
    with closing(SessionProfile(source_path, existing=True)) as source:
        return checkpoint_locked(source, destination_path)


def checkpoint_locked(source, destination_path):
    """Copy a profile while the caller keeps its original session lock."""
    destination_path = destination_path.expanduser().absolute()
    parent = destination_path.parent.resolve(strict=True)
    name = destination_path.name
    with ExitStack() as stack:
        if parent.is_relative_to(source.path):
            raise RuntimeError('Place the checkpoint outside the source profile')
        parent_fd = open_entry(stack, parent, DIRECTORY_FLAGS, None)
        stage = stack.enter_context(tempfile.TemporaryDirectory(prefix='.luma-checkpoint-',
                                                                dir=f'/proc/self/fd/{parent_fd}'))
        output = stack.enter_context(closing(SessionProfile(Path(stage))))
        config = PROFILE_DIRS['XDG_CONFIG_HOME']
        original = open_entry(stack, config, DIRECTORY_FLAGS, source.directory)
        copy = open_entry(stack, config, DIRECTORY_FLAGS, output.directory)
        copy_config(original, copy, Path(config))
        os.fsync(output.directory)
        publish(parent_fd, Path(stage).name, name)
    return parent/name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest='command', required=True)
    save = subcommands.add_parser('checkpoint', help='save settings as a new inactive profile')
    save.add_argument('source', type=Path)
    save.add_argument('destination', type=Path)
    args = parser.parse_args()
    try:
        print(checkpoint(args.source, args.destination))
    except (OSError, RuntimeError) as error:
        parser.exit(1, f'Checkpoint failed: {error}\n')


if __name__ == '__main__':
    main()
