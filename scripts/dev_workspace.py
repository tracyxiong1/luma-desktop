"""Private, disposable source snapshots for trusted local development."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile


def git(root, *args):
    return subprocess.check_output(['git', '--no-optional-locks', *args], cwd=root)


def identifier(path):
    return hashlib.sha256(os.fsencode(path)).hexdigest()[:20]


def private(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f'Expected a private directory owned by this user: {path}')
    return path


@contextmanager
def lock(path, *, shared=False, wait=False):
    fd = os.open(path, os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'r+b') as guard:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(fd, mode if wait else mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f'Busy: {path.name}. Check ./luma dev status before retrying.') from None
        # Do not explicitly unlock. A preview launched with pass_fds keeps the lease.
        yield guard.fileno()


def write_json(path, value):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as file:
        json.dump(value, file, sort_keys=True)
        file.write('\n')
    os.replace(file.name, path)


def mounted(path):
    name = os.fsencode(path)
    for line in Path('/proc/self/mountinfo').read_bytes().splitlines():
        point = re.sub(rb'\\([0-7]{3})', lambda m: bytes([int(m[1], 8)]), line.split()[4])
        if point == name or point.startswith(name + b'/'):
            return True
    return False


def remove_tree(path):
    """Some verified runtimes have read-only directories. Never descend into links."""
    if path.resolve() != path or path.is_symlink() or not shutil.rmtree.avoids_symlink_attacks:
        raise ValueError(f'Cannot safely remove {path}')
    if not path.exists():
        return
    if mounted(path):
        raise ValueError(f'Unmount volumes under {path} before cleaning.')
    for _, _, _, fd in os.fwalk(path):
        if os.fstat(fd).st_mode & 0o700 != 0o700:
            os.fchmod(fd, 0o700)
    shutil.rmtree(path)


def snapshot(root, destination):
    """Include working edits and new source, but never follow links or copy ignored build trees."""
    names = git(root, 'ls-files', '--cached', '--others', '--exclude-standard', '-z')
    tree = hashlib.sha256()
    destination.mkdir(mode=0o700)
    for raw in sorted(set(names.split(b'\0')) - {b''}):
        relative = Path(os.fsdecode(raw))
        if relative.parts[0] in {'.local', 'target', '.git', '.codex', '.github', '.venv'}:
            continue
        source = root / relative
        try:
            info = source.lstat()
        except FileNotFoundError:  # tracked deletion
            continue
        if not stat.S_ISREG(info.st_mode) or source.resolve() != source:
            raise ValueError(f'Expected a regular source file: {relative}')
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(0o700 if info.st_mode & 0o111 else 0o600)
        with target.open('rb') as stream:
            tree.update(raw + b'\0' + bytes([bool(info.st_mode & 0o111)]) +
                        hashlib.file_digest(stream, 'sha256').digest())
    return tree.hexdigest()


def location(variable, default):
    value = Path(os.environ.get(variable, ''))
    return (value if value.is_absolute() else Path.home() / default).resolve()


class Workspace:
    def __init__(self, root):
        self.root = root.resolve()
        common = git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir').rstrip(b'\n')
        repo = identifier(Path(os.fsdecode(common)).resolve())
        # A linked checkout recreated at the same path must not adopt the previous profile.
        marker = self.root/'.git'
        generation = marker.stat().st_ctime_ns if marker.is_file() else 0
        self.id = identifier(f'{self.root}\0{generation}')
        cache = location('XDG_CACHE_HOME', '.cache')
        state = location('XDG_STATE_HOME', '.local/state')
        if any(base.is_relative_to(self.root) for base in (cache, state)):
            raise ValueError('Choose cache and state directories outside the worktree.')
        self.shared = private(private(cache / 'luma-desktop/dev') / repo)
        if state.is_relative_to(self.shared):
            raise ValueError('Choose a state directory outside the development cache.')
        self.work = private(private(self.shared / 'workspaces') / self.id)
        self.state = state / 'luma-desktop/dev' / repo / self.id

    def primary(self):
        first = git(self.root, 'worktree', 'list', '--porcelain', '-z').split(b'\0')[0]
        return Path(os.fsdecode(first.removeprefix(b'worktree ')))

    def checkout(self, directory):
        before = git(self.root, 'rev-parse', 'HEAD').decode().strip()
        digest = snapshot(self.root, directory)
        if git(self.root, 'rev-parse', 'HEAD').decode().strip() != before:
            raise RuntimeError('HEAD changed during setup. Retry from a stable checkout.')
        return dict(head=before, source_sha256=digest)
