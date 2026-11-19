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


def list_items(path):
    items = []
    with os.scandir(path) as directory:
        for ordinal, entry in enumerate(directory):
            if ordinal >= MAX_DIRECTORY_ENTRIES:
                return dict(rows=[], message='This desktop folder has too many entries to display.')
            if entry.name.startswith('.'):
                continue
            try:
                own = entry.stat(follow_symlinks=False)
                target = entry.stat() if stat.S_ISLNK(own.st_mode) else own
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
    return dict(rows=items[:MAX_ITEMS], message=message)


def main():
    parent, path = sys.argv[1:]
    resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024,) * 2)
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != int(parent):
        return 1
    watched = watch(path)
    if watched is None:
        watched = watch(os.path.dirname(path))
    try:
        try:
            result = list_items(path)
        except FileNotFoundError:
            result = dict(rows=[], message='')
        except OSError:
            result = dict(rows=[], message='Could not read the desktop folder.')
        print(json.dumps(result, ensure_ascii=True), flush=True)
        if watched is not None:
            select.select([watched], [], [])
            return 0
        return 2
    finally:
        if watched is not None:
            os.close(watched)


if __name__ == '__main__':
    raise SystemExit(main())
