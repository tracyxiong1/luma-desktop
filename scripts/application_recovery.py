"""Store a bounded set of built-in application IDs for an explicitly restored session."""
import json
import os
from pathlib import Path
import stat


class ApplicationRecovery:
    def __init__(self, path, entries, *, restore):
        self.path = Path(path)
        self.entries = entries
        self.restore = restore
        self.available = True
        self.saved = frozenset()
        self.attempted = None
        self.seen = set()
        self.outcomes = {}
        self.error = None

    def matches_entry(self, desktop, argv, app_ids):
        expected, app_id = self.entries[desktop]
        # Catalog entries always include the desktop basename as the first ID.
        identities = tuple(dict.fromkeys((desktop.removesuffix('.desktop'), app_id)))
        return argv == expected and app_ids == identities

    def load(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600):
                raise ValueError('Application recovery file must be private and owned by this user')
            data = stream.read(4097)
        if len(data) > 4096:
            raise ValueError('Application recovery file exceeds its size limit')
        value = json.loads(data)
        applications = value.get('applications') if isinstance(value, dict) else None
        if (not isinstance(applications, list) or set(value) != {'version', 'applications'}
                or type(value['version']) is not int or value['version'] != 1
                or len(applications) > len(self.entries)
                or any(not isinstance(app, str) or app not in self.entries for app in applications)
                or len(set(applications)) != len(applications)):
            raise ValueError('Invalid or unsupported application recovery file')
        self.saved = frozenset(applications)

    def observe(self, mapped):
        self.seen.update(mapped)
        for app in mapped:
            if self.outcomes.get(app, {}).get('state') in ('starting', 'no_window'):
                self.outcomes[app] = {'state': 'running'}
        if not self.seen:
            # Running a fresh, empty session must not erase the previous set.
            return
        carry = self.saved - self.seen if self.restore else set()
        desired = frozenset(mapped | carry)
        if desired == self.attempted:
            return
        self.attempted = desired
        if desired == self.saved and self.error is None:
            return
        temporary = self.path.with_name('.' + self.path.name + '.tmp')
        try:
            temporary.unlink(missing_ok=True)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, 'w') as stream:
                json.dump({'version': 1, 'applications': sorted(desired)}, stream)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            self.saved = desired
            self.error = None
        except OSError as error:
            self.error = f'Could not save application recovery: {error.strerror}'

    def snapshot(self):
        return dict(status='ready' if self.error is None else 'unavailable', enabled=self.restore,
                    saved=sorted(self.saved), outcomes=dict(self.outcomes), error=self.error)
