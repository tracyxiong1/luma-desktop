"""List openable Desktop entries outside the Shell event loop."""
import ctypes
import json
import os
from pathlib import Path
import resource
import select
import stat
import sys

from application_content import FIELDS, current_identity

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'files'))
from scan import display, watch


MAX_ITEMS = 240
MAX_DIRECTORY_ENTRIES = 8192
EXTERNAL_REFRESH_SECONDS = 2.5
IDLE_REFRESH_SECONDS = 60


def list_items(path):
    items = []
    external_changes = False
    with os.scandir(path) as directory:
        for ordinal, entry in enumerate(directory):
            if ordinal >= MAX_DIRECTORY_ENTRIES:
                return dict(rows=[], message='This desktop folder has too many entries to display.'), False
            if entry.name.startswith('.'):
                continue
            try:
                own = entry.stat(follow_symlinks=False)
                link = stat.S_ISLNK(own.st_mode)
                # Target changes and writes through other hard links may not
                # produce a notification on the Desktop directory.
                external_changes |= link or (stat.S_ISREG(own.st_mode) and own.st_nlink > 1)
                target = entry.stat() if link else own
            except OSError:
                continue
            folder = stat.S_ISDIR(target.st_mode)
            if folder or stat.S_ISREG(target.st_mode):
                items.append(dict(uri=Path(entry.path).as_uri(), name=display(entry.name),
                                  identity=dict(zip(FIELDS, current_identity(own))),
                                  target_identity=dict(zip(FIELDS, current_identity(target))),
                                  folder=folder))
    items.sort(key=lambda item: (not item['folder'], item['name'].casefold(), item['uri']))
    message = 'More items are in the desktop folder.' if len(items) > MAX_ITEMS else ''
    return dict(rows=items[:MAX_ITEMS], message=message), external_changes


def main():
    parent, path = sys.argv[1:]
    resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024,) * 2)
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != int(parent):
        return 1
    watched, _ = watch(path)
    watching_directory = watched is not None
    if watched is None:
        watched, _ = watch(os.path.dirname(path))
    try:
        external_changes = False
        try:
            result, external_changes = list_items(path)
        except FileNotFoundError:
            result = dict(rows=[], message='')
        except OSError:
            result = dict(rows=[], message='Could not read the desktop folder.')
        print(json.dumps(result, ensure_ascii=True), flush=True)
        if watched is not None:
            # An aliased Desktop path can be retargeted without changing the
            # inode being watched. Reconcile sooner for links and missing paths.
            # The idle interval covers changes the filesystem did not report.
            aliased_path = os.path.realpath(path) != os.path.normpath(path)
            needs_fast_refresh = external_changes or aliased_path or not watching_directory
            timeout = EXTERNAL_REFRESH_SECONDS if needs_fast_refresh else IDLE_REFRESH_SECONDS
            select.select([watched], [], [], timeout)
            return 0
        return 2
    finally:
        if watched is not None:
            os.close(watched)


if __name__ == '__main__':
    raise SystemExit(main())
