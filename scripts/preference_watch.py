"""Share Qt's filesystem monitor among the session preference objects in one process."""
import stat

from PySide6.QtCore import QCoreApplication, QFileSystemWatcher, QObject, Signal, Slot


class PreferenceWatch(QObject):
    changed = Signal()

    def __init__(self, owner, path, *, watch_file=False):
        super().__init__(owner)
        self.path = path
        self.directory = str(path.parent)
        self.watch_file = watch_file
        app = QCoreApplication.instance()
        monitor = app.findChild(QFileSystemWatcher, 'lumaPreferenceWatcher')
        if monitor is None:
            monitor = QFileSystemWatcher(app)
            monitor.setObjectName('lumaPreferenceWatcher')
        self.monitor = monitor
        if self.directory not in monitor.directories():
            monitor.addPath(self.directory)
        monitor.directoryChanged.connect(self.notice)
        if watch_file:
            self.add_file()
            monitor.fileChanged.connect(self.notice)

    def add_file(self):
        if str(self.path) in self.monitor.files():
            return
        try:
            if stat.S_ISREG(self.path.lstat().st_mode):
                self.monitor.addPath(str(self.path))
        except OSError:
            pass

    @Slot(str)
    def notice(self, path):
        if path == self.directory or (self.watch_file and path == str(self.path)):
            if self.watch_file:
                self.add_file()
            self.changed.emit()
