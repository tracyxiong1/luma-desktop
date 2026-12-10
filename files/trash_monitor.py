"""Observe the Trash contents off the Shell UI thread."""
import os
import sys

from PySide6.QtCore import QCoreApplication, QFileSystemWatcher, QSocketNotifier, QTimer

from trash_entries import private_directory, trash_roots


def main():
    app = QCoreApplication(sys.argv)
    watcher = QFileSystemWatcher(app)
    debounce = QTimer(app, singleShot=True, interval=60)
    reconcile = QTimer(app, interval=5000)
    # Shell owns the write end. A crash or replacement retires this observer.
    parent = QSocketNotifier(sys.stdin.fileno(), QSocketNotifier.Type.Read, app)
    parent.activated.connect(app.quit)

    def schedule():
        if not debounce.isActive():
            debounce.start()

    def refresh():
        wanted = set()
        items = set()
        for root, _, _ in trash_roots():
            if root.parent.is_dir():
                wanted.add(str(root.parent))
            if private_directory(root):
                wanted.add(str(root))
                if private_directory(root/'files'):
                    items.add(str(root/'files'))
        wanted.update(items)
        current = set(watcher.directories())
        if removed := sorted(current-wanted):
            watcher.removePaths(removed)
        # Mount listings include directories this user cannot read. Recheck
        # access on each scan so newly readable mounts still gain a watch.
        if added := sorted(path for path in wanted - current if os.access(path, os.R_OK)):
            failed = watcher.addPaths(added)
            if len(failed) < len(added):
                # Recheck any directories that changed while watches were installed.
                schedule()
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

    watcher.directoryChanged.connect(schedule)
    debounce.timeout.connect(refresh)
    # Reconcile mount topology and filesystems whose changes bypass inotify.
    reconcile.timeout.connect(refresh)
    reconcile.start()
    QTimer.singleShot(0, refresh)
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
