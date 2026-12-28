"""Per-session visibility settings shared by Settings and Shell."""
import os
from pathlib import Path
import stat

from PySide6.QtCore import QIODevice, QObject, Property, QSaveFile, Signal, Slot

from preference_watch import PreferenceWatch


class DesktopVisibilityPreference(QObject):
    changed = Signal()

    def __init__(self, parent, kind, *, editable=False):
        super().__init__(parent)
        self.path = Path(os.environ['XDG_CONFIG_HOME'])/f'show-desktop-{kind}'
        self.label = {'items': 'desktop items', 'calendar': 'calendar widget'}[kind]
        self.editable = editable
        self.enabled = False
        self.error = ''
        topic = 'DesktopItems' if kind == 'items' else 'DesktopCalendar'
        self.watcher = PreferenceWatch(self, self.path, topic=topic)
        self.watcher.changed.connect(self.reload)
        self.reload()

    @Property(bool, notify=changed)
    def shown(self):
        return self.enabled

    @Property(str, notify=changed)
    def message(self):
        return self.error

    def reload(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
            with os.fdopen(fd, 'rb') as settings:
                if not stat.S_ISREG(os.fstat(settings.fileno()).st_mode):
                    raise ValueError
                data = settings.read(4)
            if data not in (b'1\n', b'0\n'):
                raise ValueError
            enabled = data == b'1\n'
        except FileNotFoundError:
            enabled = False
        except (OSError, ValueError):
            self.set_state(self.enabled, f'Could not read the {self.label} setting.')
            return
        self.set_state(enabled)

    def set_state(self, enabled, error=''):
        if (enabled, error) != (self.enabled, self.error):
            self.enabled, self.error = enabled, error
            self.changed.emit()

    @Slot(bool)
    def setShown(self, enabled):
        if not self.editable:
            return
        output = QSaveFile(str(self.path))
        data = b'1\n' if enabled else b'0\n'
        if (not output.open(QIODevice.WriteOnly) or output.write(data) != len(data)
                or not output.commit()):
            self.set_state(self.enabled, f'Could not save the {self.label} setting.')
            return
        self.watcher.published()
        self.set_state(enabled)
