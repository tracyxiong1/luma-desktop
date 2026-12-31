"""Watch the XDG application trees owned by the session catalog worker."""
import os
import time

from desktop_catalog import data_roots
from desktop_package import activate

activate()
from luma.files.directory import (
    DirectoryWatches, ENTRY_EVENTS, EVENT, IN_IGNORED, IN_ISDIR, IN_ONLYDIR, IN_Q_OVERFLOW, SELF_EVENTS,
)

WATCH_LIMIT = 512
COALESCE_SECONDS = .15
RETRY_SECONDS = 1
RECONCILE_SECONDS = 10


class CatalogWatch(DirectoryWatches):
    def __init__(self, environment):
        super().__init__()
        self.roots = data_roots(environment)
        self.next_scan = float('inf')

    def sync(self, directories):
        """Follow topology from the last discovery, including missing roots."""
        now = time.monotonic()
        parents = {}
        for root in self.roots:
            for path in (root, root/'applications'):
                parent = path.parent
                while parent != parent.parent:
                    try:
                        if parent.is_dir():
                            break
                    except OSError:
                        # The nearest readable ancestor can still signal that
                        # the inaccessible branch was replaced or unlocked.
                        pass
                    path, parent = parent, parent.parent
                parents.setdefault(parent, set()).add(os.fsencode(path.name))
        added, complete = self.update(directories, parents, WATCH_LIMIT)
        # Re-scan after attaching new watches to cover changes between listing
        # a directory and subscribing to it. A slow pass also covers external
        # link targets and TryExec paths outside the watched directories.
        delay = COALESCE_SECONDS if added else RECONCILE_SECONDS if complete else RETRY_SECONDS
        self.next_scan = now + delay

    def changed(self):
        now = time.monotonic()
        if self.notified(lambda mask, name: mask & IN_ISDIR or name.endswith(b'.desktop')):
            self.next_scan = min(self.next_scan, now + COALESCE_SECONDS)
        return now >= self.next_scan
