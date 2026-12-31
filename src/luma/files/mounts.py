"""Read Linux mount records and locate freedesktop Trash directories."""
import os
from pathlib import Path
import re
import stat


MOUNT_ESCAPE = re.compile(rb'\\([0-7]{3})')


def read_mounts(table):
    if table is None:
        return {}
    table.seek(0)
    mounts = {}
    for line in table:
        left, _, right = line.partition(b' - ')
        fields, fs = left.split(), right.split()
        if len(fields) < 6 or len(fs) < 3:
            continue
        path = os.fsdecode(MOUNT_ESCAPE.sub(lambda match: bytes((int(match[1], 8),)), fields[4]))
        read_only = b'ro' in fields[5].split(b',') or b'ro' in fs[2].split(b',')
        mounts[fields[0]] = (path, os.fsdecode(fs[0]), read_only)
    return mounts


def private_directory(path):
    try:
        entry = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(entry.st_mode) and entry.st_uid == os.getuid() and not entry.st_mode & 0o077


def trash_roots():
    configured = os.environ.get('XDG_DATA_HOME', '')
    data = Path(configured) if os.path.isabs(configured) else Path.home()/'.local/share'
    yield data/'Trash', data, True
    uid = str(os.getuid())
    with open('/proc/self/mountinfo', 'rb') as table:
        mounts = read_mounts(table)
    pseudo = {'proc', 'sysfs', 'devtmpfs', 'devpts', 'cgroup', 'cgroup2', 'mqueue', 'securityfs',
              'debugfs', 'tracefs', 'pstore', 'configfs', 'fusectl', 'bpf', 'autofs'}
    for directory in sorted({Path(path) for path, kind, _ in mounts.values() if kind not in pseudo}):
        shared = directory/'.Trash'
        try:
            mode = shared.lstat().st_mode
        except OSError:
            mode = 0
        if stat.S_ISDIR(mode) and mode & stat.S_ISVTX:
            yield shared/uid, directory, False
        yield directory/('.Trash-'+uid), directory, False
