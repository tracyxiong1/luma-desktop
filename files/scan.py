"""Filesystem reads for Files, in a disposable process outside its UI loop."""
import datetime
import ctypes
import errno
from functools import lru_cache
import json
import locale
import os
from pathlib import Path
import re
import select
import stat
import sys
import time
import unicodedata

POLL_INTERVAL = 2.0
LINKED_ENTRIES_PER_POLL = 128
BREADCRUMB_TARGETS_PER_POLL = 32
VOLUME_TARGETS_PER_POLL = 16
METADATA_POLL_BUDGET = 0.025
MOUNT_ESCAPE = re.compile(rb'\\([0-7]{3})')
NAME_NUMBERS = re.compile(r'(\d+)')
SPECIAL_TYPES = {
    stat.S_IFIFO: 'FIFO',
    stat.S_IFSOCK: 'Socket',
    stat.S_IFCHR: 'Character device',
    stat.S_IFBLK: 'Block device',
}


def display(value):
    # Keep undecodable Linux names in internal paths, replace only for display.
    text = os.fsencode(str(value)).decode('utf-8', 'replace')
    return ''.join(({'\n': '\\n', '\r': '\\r', '\t': '\\t'}.get(c, f'\\x{ord(c):02x}')
                    if ord(c)<32 or ord(c)==127 else c)for c in text)


def access(path, mode):
    return os.access(path, mode, effective_ids=True)


def stat_identity(entry):
    return dict(dev=entry.st_dev, ino=entry.st_ino, mode=entry.st_mode, size=entry.st_size,
                mtime=entry.st_mtime_ns, ctime=entry.st_ctime_ns)


def directory_target(path, read_only=False):
    target = dict(available=False, read_only=read_only)
    try:
        entry = os.lstat(path)
        linked = stat.S_ISLNK(entry.st_mode)
        directory = os.stat(path) if linked else entry
        target['available'] = stat.S_ISDIR(directory.st_mode) and access(path, os.R_OK | os.X_OK)
        target['read_only'] = read_only or not access(path, os.W_OK)
        if target['available'] and not target['read_only']:
            target['_directory_identity'] = dict(dev=directory.st_dev, ino=directory.st_ino)
            if linked:
                target['_link_identity'] = stat_identity(entry)
    except OSError:
        pass
    return target


def size_label(size):
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if size < 1024 or unit == 'TiB':
            return f'{size:d} B' if unit == 'B' else f'{size:.1f} {unit}'
        size /= 1024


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


def inspect_place(item):
    return dict(item, label=display(item['label']),
                **directory_target(item['path'], item.get('read_only', False)))


def ordinary_places(initial, folders):
    home = str(Path.home())
    result = [dict(label='Home', path=home, mount=False, standard=True)]
    for label, path in folders.items():
        if os.path.isdir(path) and not any(item['path'] == path for item in result):
            result.append(dict(label=label, path=path, mount=False, standard=True))
    remote = os.environ.get('LUMA_REMOTE_FILE_ROOT')
    if remote:
        for label in ('Inbox', 'Outbox'):
            path = str(Path(remote) / label)
            if os.path.isdir(path):
                result.append(dict(label='Remote ' + label, path=path, mount=False))
    if not any(item['path'] == initial for item in result):
        result.append(dict(label=Path(initial).name or '/', path=initial, mount=False))
    return [inspect_place(item) for item in result]


def volume_candidates(mounts):
    root_place = dict(label='Filesystem', path='/', mount=True, read_only=False, standard=True)
    result = [root_place]
    pseudo = {'proc', 'sysfs', 'devtmpfs', 'devpts', 'tmpfs', 'cgroup', 'cgroup2',
              'mqueue', 'securityfs', 'debugfs', 'tracefs', 'pstore', 'configfs', 'fusectl', 'bpf', 'autofs'}
    seen = {'/'}
    for path, filesystem, read_only in mounts.values():
        if path == '/':
            root_place['read_only'] = read_only
            continue
        if (path.startswith(('/proc/', '/sys/', '/dev/')) or
                (path.startswith('/run/') and not path.startswith('/run/media/'))):
            continue
        if path in seen or filesystem in pseudo:
            continue
        seen.add(path)
        result.append(dict(label=Path(path).name or path, path=path, mount=True, read_only=read_only))
    return result


def inspect_volume(candidate, known=False):
    # mountinfo also includes file bind mounts. Keep known directory volumes
    # visible as unavailable if a permission change prevents resolving them.
    if known or os.path.isdir(candidate['path']):
        return inspect_place(candidate)
    return None


def mount_change_affects_folder(previous, current, paths):
    for identity in previous.keys() | current.keys():
        old, new = previous.get(identity), current.get(identity)
        if old == new:
            continue
        for entry in (old, new):
            if entry is not None:
                mount = Path(entry[0])
                if any(path.is_relative_to(mount) or mount.parent == path for path in paths):
                    return True
    return False


def name_order(row):
    parts = NAME_NUMBERS.split(unicodedata.normalize('NFC', row['name'].casefold()))
    # The split leaves text at even positions and decimal numbers at odd ones.
    # Compare all significant runs before resolving differences in zero padding.
    natural = tuple(int(part) if index % 2 else locale.strxfrm(part)
                    for index, part in enumerate(parts))
    padding = tuple(len(part) for part in parts[1::2])
    return natural, padding, os.fsencode(row['_name'])


def entry_access(path, directory):
    return dict(read_only=not access(path, os.W_OK),
                readable=access(path, os.R_OK | (os.X_OK if directory else 0)))


def inspect_link(path):
    try:
        target = os.stat(path)
    except OSError as error:
        return None, dict(unavailable=True, link_error=error.errno)
    return target, entry_access(path, stat.S_ISDIR(target.st_mode))


def linked_entry_signature(status, attributes):
    # A read can update atime without changing any listed metadata.
    return (stat_identity(status) if status is not None else None, attributes)


def poll_linked_entries(entries, cursor):
    deadline = time.monotonic() + METADATA_POLL_BUDGET
    for _ in range(min(len(entries), LINKED_ENTRIES_PER_POLL)):
        path, symlink, previous = entries[cursor]
        try:
            if symlink:
                status, attributes = inspect_link(path)
            else:
                status, attributes = os.lstat(path), entry_access(path, False)
        except OSError:
            return True, cursor
        if linked_entry_signature(status, attributes) != previous:
            return True, cursor
        cursor = (cursor + 1) % len(entries)
        if time.monotonic() >= deadline:
            break
    return False, cursor


@lru_cache(maxsize=1)
def mime_database():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
    from content_handlers import Gio
    return Gio()


@lru_cache(maxsize=256)
def type_description(database, mime):
    return display(database.description(mime)[:160])


def file_type(row, database):
    if row['directory'] or row['unavailable']:
        return row['kind']
    mode = (row.get('_target_identity') or row['_identity'])['mode']
    label = SPECIAL_TYPES.get(stat.S_IFMT(mode))
    if stat.S_ISREG(mode) and not row['link'] and row['_name'].endswith('.crdownload'):
        return 'Incomplete download'
    if stat.S_ISREG(mode) and database is not None:
        try:
            mime, uncertain = database.content_type(row['_name'], None)
            if not uncertain and mime != 'application/octet-stream':
                label = type_description(database, mime)
                if mime.startswith('image/'):
                    row['artwork'] = 'image'
                elif mime == 'application/pdf':
                    row['artwork'] = 'pdf'
                elif mime in ('application/zip', 'application/x-tar', 'application/x-compressed-tar',
                              'application/x-xz-compressed-tar', 'application/x-bzip-compressed-tar',
                              'application/x-7z-compressed', 'application/vnd.rar'):
                    row['artwork'] = 'archive'
        except ValueError:
            pass
    if not label:
        return row['kind']
    return f'{label} link' if row['link'] else label


def scan(request):
    path = request['path']
    entries = []
    linked_entries = []
    rules=request.get('filter',[])
    describe_types = request.get('describe_types', False)
    needs_mime = any(kind == 1 for kind, _ in rules)
    database = None
    if needs_mime or describe_types:
        try:
            database = mime_database()
        except (AttributeError, OSError):
            if needs_mime:
                raise
    if rules:
        import fnmatch
    with os.scandir(path) as source:
        for entry in source:
            if not request['hidden'] and entry.name.startswith('.'):
                continue
            row = dict(_name=entry.name, _path=entry.path, name=display(entry.name),
                       directory=False, link=False, unavailable=False, size=0, modified=0,
                       size_label='—', modified_label='—', kind='File', read_only=True, readable=False)
            try:
                own = entry.stat(follow_symlinks=False)
                row['_identity'] = stat_identity(own)
                row['link'] = stat.S_ISLNK(own.st_mode)
                target = own
                if row['link']:
                    target, attributes = inspect_link(entry.path)
                    # A filtered-out link can become eligible after its target changes.
                    snapshot = linked_entry_signature(target, attributes)
                    linked_entries.append((entry.path, True, snapshot))
                    row.update(attributes)
                    if target is None:
                        target = own
                    else:
                        row['_target_identity'] = snapshot[0]
                else:
                    attributes = entry_access(entry.path, stat.S_ISDIR(target.st_mode))
                    row.update(attributes)
                    # A directory watch can miss changes made through another name.
                    if stat.S_ISREG(own.st_mode) and own.st_nlink > 1:
                        linked_entries.append((entry.path, False, linked_entry_signature(own, attributes)))
                row.update(directory=stat.S_ISDIR(target.st_mode), size=target.st_size,
                           modified=target.st_mtime_ns)
                if row['directory'] and row['link']:
                    row['_directory_identity'] = dict(dev=target.st_dev, ino=target.st_ino)
                row['kind'] = ('Folder' if row['directory'] else 'File') + (' link' if row['link'] else '')
                if row['unavailable']:
                    row['kind'] = ('Broken link' if row.get('link_error') in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)
                                   else 'Inaccessible link' if row.get('link_error') in (errno.EACCES, errno.EPERM)
                                   else 'Unavailable link')
                row['size_label'] = '—' if row['directory'] else size_label(row['size'])
                row['modified_label'] = datetime.datetime.fromtimestamp(target.st_mtime).strftime('%Y-%m-%d %H:%M')
            except (OSError, OverflowError, ValueError):
                row.update(unavailable=True, kind='Unavailable')
            if request.get('directory_only')and not row['directory']:continue
            if rules and not row['directory']:
                content_type=database.content_type(entry.path,b'')[0]if needs_mime else None
                if not any(fnmatch.fnmatchcase(entry.name,value)if kind==0 else database.is_a(content_type,value)for kind,value in rules):continue
            if describe_types:
                row['type_label'] = file_type(row, database)
            entries.append(row)
    key = request['sort']
    def order(row):
        name = name_order(row)
        if key == 'kind' and describe_types:
            label = row['type_label']
            if row['link'] and not row['unavailable'] and not row['directory']:
                label = label.removesuffix(' link')
            return locale.strxfrm(unicodedata.normalize('NFC', label.casefold())), name
        return name if key == 'name' else (row[key], name)
    # Keep folders first for both ascending and descending order.
    entries = sorted([r for r in entries if r['directory']], key=order, reverse=request['descending']) + sorted(
        [r for r in entries if not r['directory']], key=order, reverse=request['descending'])
    return entries, linked_entries


def emit(message):
    print(json.dumps(message, ensure_ascii=True), flush=True)


def watch(path):
    # Watch setup can itself touch slow filesystems; keep it in this worker.
    libc = ctypes.CDLL(None, use_errno=True)
    libc.inotify_init1.argtypes = [ctypes.c_int]
    libc.inotify_init1.restype = ctypes.c_int
    libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    libc.inotify_add_watch.restype = ctypes.c_int
    fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
    if fd < 0:
        return None, ctypes.get_errno()
    if libc.inotify_add_watch(fd, os.fsencode(path), 0x00000fce) < 0:
        error = ctypes.get_errno()
        os.close(fd)
        return None, error
    return fd, None


def checked_scan(request, folder):
    path = request['path']
    if not stat.S_ISDIR(folder.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR))
    if not access(path, os.R_OK | os.X_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
    entries, links = scan(request)
    if not os.path.samestat(folder, os.stat(path)):
        raise OSError(errno.ESTALE, 'The folder changed while it was being read.')
    if not access(path, os.R_OK | os.X_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
    return entries, not access(path, os.W_OK), links


def resolve_original(path, link_identity, target_identity):
    try:
        if stat_identity(os.lstat(path)) != link_identity:
            return {'error': 'The selected link changed. Select it again.'}
        target = os.path.realpath(path, strict=True)
        identity = stat_identity(os.lstat(target))
        if identity != stat_identity(os.stat(path)):
            return {'error': 'The link target changed. Select the link again.'}
        if target_identity is None or any(identity[key] != target_identity[key] for key in ('dev', 'ino')):
            return {'error': 'The link target changed. Select the link again.'}
        if stat_identity(os.lstat(path)) != link_identity:
            return {'error': 'The selected link changed. Select it again.'}
    except OSError:
        return {'error': 'The original item could not be found or accessed.'}
    return {'path': target, 'identity': identity}


def main():
    request = json.loads(sys.stdin.readline())
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    libc.prctl.restype = ctypes.c_int
    if libc.prctl(1, 9, 0, 0, 0) != 0 or os.getppid()!=request.get('parent_pid', os.getppid()):
        return 1
    watched = table = None
    mounted = {}
    locations, candidates, volumes = [], [], []
    volume_cursor = 0
    paths = set()
    breadcrumb_paths = ()
    breadcrumbs = []
    breadcrumb_cursor = 0

    def refresh_volume_permissions():
        nonlocal volume_cursor
        changed = False
        deadline = time.monotonic() + METADATA_POLL_BUDGET
        for _ in range(min(VOLUME_TARGETS_PER_POLL, len(candidates))):
            index = volume_cursor
            current = inspect_volume(candidates[index], known=volumes[index] is not None)
            if current != volumes[index]:
                volumes[index] = current
                changed = True
            volume_cursor = (index + 1) % len(candidates)
            if time.monotonic() >= deadline:
                break
        return changed

    def refresh_places(*, check_mounts=False, periodic=False, publish=False):
        nonlocal locations, candidates, volumes, volume_cursor, mounted
        current_locations = ordinary_places(request['initial'], request.get('standard_folders', {}))
        changed = current_locations != locations
        locations = current_locations
        affects_folder = False
        current_mounts = read_mounts(table) if check_mounts else mounted
        if publish or current_mounts != mounted:
            candidates = volume_candidates(current_mounts)
            current_volumes = [inspect_volume(candidate) for candidate in candidates]
            changed |= current_volumes != volumes
            affects_folder = mount_change_affects_folder(mounted, current_mounts, paths)
            volumes, mounted = current_volumes, current_mounts
            volume_cursor = 0
        elif periodic:
            changed |= refresh_volume_permissions()
        if publish or changed:
            emit(dict(event='places', places=locations + [item for item in volumes if item is not None]))
        if affects_folder:
            emit(dict(event='changed'))

    def refresh_breadcrumbs():
        nonlocal breadcrumb_cursor
        updates = []
        deadline = time.monotonic() + METADATA_POLL_BUDGET
        for _ in range(min(len(breadcrumb_paths), BREADCRUMB_TARGETS_PER_POLL)):
            depth = breadcrumb_cursor
            target = directory_target(breadcrumb_paths[depth])
            if target != breadcrumbs[depth]:
                breadcrumbs[depth] = target
                updates.append((depth, target))
            breadcrumb_cursor = (depth + 1) % len(breadcrumb_paths)
            if time.monotonic() >= deadline:
                break
        if updates:
            emit(dict(event='breadcrumb_targets', updates=updates))

    try:
        path = request['path']
        if request.get('folder_matches'):
            import heapq
            prefix = request['prefix'].casefold()

            def matches():
                with os.scandir(path) as entries:
                    for entry in entries:
                        name = entry.name
                        if name.startswith('.') and not prefix.startswith('.'):
                            continue
                        if name.casefold().startswith(prefix) and name == display(name):
                            try:
                                if entry.is_dir():
                                    yield name
                            except OSError:
                                continue

            emit(dict(names=heapq.nsmallest(6, matches(), key=lambda name: (name.casefold(), name))))
            return 0
        if request.get('original_probe'):
            emit(resolve_original(path, request['link_identity'], request['target_identity']))
            return 0
        if request.get('task_result_probe'):
            try:
                entry = stat_identity(os.lstat(path))
            except OSError:
                entry = None
            emit(dict(matches=entry == request['result_identity']))
            return 0
        if request.get('address_probe'):
            try:
                entry = os.lstat(path)
                is_directory = stat.S_ISDIR(entry.st_mode) or (stat.S_ISLNK(entry.st_mode) and os.path.isdir(path))
                if request.get('check_access'):
                    if request.get('directory_only') and not is_directory:
                        raise NotADirectoryError()
                    folder = path if is_directory else os.path.dirname(path)
                    if not access(folder, os.R_OK | os.X_OK):
                        raise PermissionError()
            except OSError as error:
                reason = ('denied' if isinstance(error, PermissionError) else
                          'not_directory' if isinstance(error, NotADirectoryError) else
                          'missing' if isinstance(error, FileNotFoundError) else 'other')
                emit(dict(event='address_probe', reason=reason))
            else:
                emit(dict(event='address_probe', identity=None if is_directory else stat_identity(entry)))
            return 0
        if request.get('favorite_drop_probe'):
            emit(directory_target(path))
            return 0
        if not request.get('drop_probe'):
            try:
                table = open('/proc/self/mountinfo', 'rb')
            except OSError:
                pass
        paths = {Path(path), Path(os.path.realpath(path))}
        mounted = read_mounts(table)
        entry = os.lstat(path) if request.get('breadcrumb_targets') else None
        folder = os.stat(path)
        if request.get('drop_probe'):
            if not stat.S_ISDIR(folder.st_mode):
                raise NotADirectoryError(errno.ENOTDIR, 'The drop destination is not a directory.')
            if not access(path, os.R_OK | os.X_OK):
                raise PermissionError(errno.EACCES, 'The drop destination could not be accessed.')
            read_only = not access(path, os.W_OK)
            if not os.path.samestat(folder, os.stat(path)):
                raise OSError(errno.ESTALE, 'The drop destination changed during the check.')
            emit(dict(event='drop_probe', read_only=read_only,
                      directory_identity=dict(dev=folder.st_dev, ino=folder.st_ino)))
            return 0
        categories = (locale.LC_COLLATE, locale.LC_MESSAGES) if request.get('describe_types') else (locale.LC_COLLATE,)
        for category in categories:
            try:
                locale.setlocale(category, '')
            except locale.Error:
                # Keep the process default when the requested locale is unavailable.
                pass
        watched, watch_error = watch(path)
        entries, read_only, linked_entries = checked_scan(request, folder)
        entry_identity = None
        if entry is not None:
            current = Path(path)
            breadcrumb_paths = (*reversed(current.parents), current)
            breadcrumbs = [directory_target(component) for component in breadcrumb_paths]
            if not (os.path.samestat(entry, os.lstat(path)) and os.path.samestat(folder, os.stat(path))):
                raise OSError(errno.ESTALE, 'The folder changed while its path was being read.')
            entry_identity = dict(dev=entry.st_dev, ino=entry.st_ino)
        emit(dict(event='begin', count=len(entries)))
        for index in range(0, len(entries), 256):
            emit(dict(event='rows', rows=entries[index:index+256]))
        locations = ordinary_places(request['initial'], request.get('standard_folders', {}))
        candidates = volume_candidates(mounted)
        volumes = [inspect_volume(candidate) for candidate in candidates]
        emit(dict(event='done', read_only=read_only,
                  directory_identity=dict(dev=folder.st_dev, ino=folder.st_ino),
                  directory_entry_identity=entry_identity,
                  name_max=os.pathconf(path, 'PC_NAME_MAX'),
                  watching=True, watch_mode='poll' if watched is None else 'inotify',
                  watch_errno=watch_error, places=locations + [item for item in volumes if item is not None],
                  breadcrumb_targets=breadcrumbs))

        while watched is None:
            # Per-user inotify limits can be exhausted by unrelated processes.
            # Install the replacement watch before the final check to cover the gap.
            time.sleep(POLL_INTERVAL)
            refresh_places(check_mounts=table is not None, periodic=True)
            current = os.stat(path)
            current_entry = os.lstat(path) if entry is not None else None
            watched, _ = watch(path)
            updated, updated_read_only, linked_entries = checked_scan(request, current)
            if (not os.path.samestat(folder, current) or updated != entries
                    or (entry is not None and not os.path.samestat(entry, current_entry))
                    or updated_read_only != read_only):
                emit(dict(event='changed'))
            else:
                refresh_breadcrumbs()
            folder, entry = current, current_entry
            entries, read_only = updated, updated_read_only
            del updated
            if watched is not None:
                emit(dict(event='watch_restored'))
        del entries
        notifications = select.poll()
        notifications.register(watched, select.POLLIN)
        if table is not None:
            notifications.register(table, select.POLLPRI)
        check_at = time.monotonic() + POLL_INTERVAL
        linked_entry_cursor = 0
        while True:
            delay = max(1, int((check_at - time.monotonic()) * 1000))
            ready = {fd for fd, _ in notifications.poll(delay)}
            now = time.monotonic()
            periodic = now >= check_at
            if periodic:
                check_at = now + POLL_INTERVAL
                # inotify follows the watched inode. A replaced link or an
                # ancestor path can point elsewhere without touching it.
                if (not os.path.samestat(folder, os.stat(path))
                        or (entry is not None and not os.path.samestat(entry, os.lstat(path)))):
                    emit(dict(event='changed'))
                    break
                if linked_entries and watched not in ready:
                    changed, linked_entry_cursor = poll_linked_entries(linked_entries, linked_entry_cursor)
                    if changed:
                        emit(dict(event='changed'))
                        break
                if breadcrumb_paths and watched not in ready:
                    refresh_breadcrumbs()
            mount_notice = table is not None and table.fileno() in ready
            if periodic or mount_notice:
                refresh_places(check_mounts=mount_notice, periodic=periodic)
            if watched in ready:
                if not os.read(watched, 65536):
                    break
                emit(dict(event='changed'))
                time.sleep(.1)
    except OSError as error:
        keep_locations = (not request.get('drop_probe') and not request.get('favorite_drop_probe')
                          and error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ESTALE, errno.EACCES, errno.EPERM))
        emit(dict(event='error', message=error.strerror or str(error), errno=error.errno,
                  keep_locations=keep_locations))
        if keep_locations:
            # A remount, a recreated path, or a permission change can make the
            # same directory browsable again without an explicit refresh.
            if watched is not None:
                os.close(watched)
                watched = None
            try:
                notifications = select.poll()
                refresh_places(check_mounts=True, publish=True)
                if table is not None:
                    notifications.register(table, select.POLLPRI)
                while True:
                    ready = notifications.poll(round(POLL_INTERVAL * 1000))
                    refresh_places(check_mounts=bool(ready), periodic=True)
                    if os.path.isdir(path) and access(path, os.R_OK | os.X_OK):
                        emit(dict(event='changed'))
                        break
            except OSError:
                pass
    finally:
        if watched is not None: os.close(watched)
        if table is not None: table.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
