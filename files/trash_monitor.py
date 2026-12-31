"""Observe the Trash contents off the Shell UI thread."""
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import select
import sys
import time

# Load the bootstrap from this installation without broadening the module search path.
spec = spec_from_file_location('desktop_package', Path(__file__).resolve().parents[1]/'scripts/desktop_package.py')
bootstrap = module_from_spec(spec)
spec.loader.exec_module(bootstrap)
bootstrap.activate()
from luma.files.directory import DirectoryWatches
from luma.files.mounts import private_directory, trash_roots

RECONCILE = 5
DEBOUNCE = .06


def refresh(watcher):
    parents, items = {}, set()
    for root, mount, home in trash_roots():
        # Mounts such as /tmp can see constant unrelated writes. Only
        # follow the creation or replacement of a possible Trash directory.
        if root.parent.is_dir() and os.access(root.parent, os.R_OK):
            children = parents.setdefault(root.parent, set())
            children.add(os.fsencode(root.name))
            if not home and root.parent == mount:
                children.add(b'.Trash')
        if private_directory(root):
            parents.setdefault(root, set()).add(b'files')
            if private_directory(root/'files'):
                items.add(root/'files')
    added, _ = watcher.update(items, parents)
    state = 'empty'
    for path in items:
        try:
            with os.scandir(path) as entries:
                if next(entries, None) is not None:
                    state = 'full'
                    break
        except OSError:
            state = 'unknown'
    print(state, flush=True)
    return added


def main():
    watcher = DirectoryWatches()
    parent = sys.stdin.fileno()
    owner = select.poll()
    owner.register(parent, select.POLLIN)
    deadline = 0
    try:
        while True:
            if time.monotonic() >= deadline:
                # Check again after subscribing, and keep a heartbeat even
                # on filesystems without notifications or at the watch limit.
                added = refresh(watcher)
                next_read = 0
                deadline = time.monotonic() + (DEBOUNCE if added else RECONCILE)
            reader = select.poll()
            reader.register(parent, select.POLLIN)
            if watcher.fd >= 0:
                reader.register(watcher.fd, select.POLLIN)
            if not reader.poll(max(0, deadline-time.monotonic())*1000):
                continue
            # Read isolated events immediately. If more arrive within the
            # same window, let inotify batch them while still watching stdin.
            wait = min(deadline, next_read) - time.monotonic()
            if owner.poll(max(0, wait)*1000):
                return 0
            next_read = time.monotonic() + DEBOUNCE
            while True:
                if watcher.notified():
                    # A batched event has already waited for its debounce.
                    deadline = 0 if wait > 0 else min(deadline, next_read)
                # Drain more than one read without waiting another window.
                if watcher.fd < 0 or time.monotonic() >= deadline or not reader.poll(0):
                    break
                if owner.poll(0):
                    return 0
    finally:
        watcher.close()


if __name__ == '__main__':
    raise SystemExit(main())
