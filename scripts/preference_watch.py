"""Share Qt's filesystem monitor among Luma objects in one process."""
import os
import stat

from PySide6.QtCore import QCoreApplication, QFileSystemWatcher, QObject, QTimer, Signal, Slot, SLOT


_PATH = '/org/luma/Preferences'
_INTERFACE = 'org.luma.Preferences'
_TOPICS = ('Appearance', 'DesktopItems', 'DesktopCalendar', 'Wallpaper')


class _Monitor(QFileSystemWatcher):
    invalidated = Signal(str)

    def __init__(self, app):
        super().__init__(app)
        self.setObjectName('lumaPreferenceWatcher')
        self.bus = None
        self.pending = set()

    @Slot('QDBusMessage')
    def hint(self, message):
        # A signal can request a reread, never specify a path or a value.
        topic = message.member()
        if message.service() == self.own_service or message.signature() or topic not in _TOPICS:
            return
        self.pending.add(topic)
        if not self.timer.isActive():
            self.timer.start()

    def flush(self):
        pending, self.pending = self.pending, set()
        for topic in _TOPICS:
            if topic in pending:
                self.invalidated.emit(topic)


def _monitor():
    app = QCoreApplication.instance()
    return app.findChild(_Monitor, 'lumaPreferenceWatcher') or _Monitor(app)


def enable_preference_hints(bus):
    """Borrow the open private session bus in Shell and Settings only."""
    runtime = os.environ.get('XDG_RUNTIME_DIR')
    if (not runtime or not os.path.isabs(runtime) or os.environ.get('XDG_CURRENT_DESKTOP') != 'Luma'
            or os.environ.get('DBUS_SESSION_BUS_ADDRESS') != f'unix:path={runtime}/bus'
            or bus is None or not bus.isConnected()):
        return
    monitor = _monitor()
    if monitor.bus is None and bus.connect('', _PATH, _INTERFACE, '', '', monitor, SLOT('hint(QDBusMessage)')):
        monitor.bus = bus
        monitor.own_service = bus.baseService()
        # Coalesce a burst without restarting the timer on every message.
        monitor.timer = QTimer(monitor, interval=16, singleShot=True)
        monitor.timer.timeout.connect(monitor.flush)


class PreferenceWatch(QObject):
    changed = Signal()

    def __init__(self, owner, path, *, watch_file=False, topic=None):
        super().__init__(owner)
        self.path = path
        self.directory = str(path.parent)
        self.watch_file = watch_file
        self.topic = topic
        self.monitor = monitor = _monitor()
        if topic:
            monitor.invalidated.connect(self.invalidated)
        if self.directory not in monitor.directories():
            monitor.addPath(self.directory)
        monitor.directoryChanged.connect(self.notice)
        if watch_file:
            self.add_file()
            monitor.fileChanged.connect(self.notice)

    def published(self):
        bus = self.monitor.bus
        if self.topic and bus is not None and bus.isConnected():
            from PySide6.QtDBus import QDBusMessage
            bus.send(QDBusMessage.createSignal(_PATH, _INTERFACE, self.topic))

    @Slot(str)
    def invalidated(self, topic):
        if topic == self.topic:
            self.changed.emit()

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
            self.monitor.pending.discard(self.topic)
            self.changed.emit()
