"""Review, install and change desktop extension grants in System Settings."""
import os
from pathlib import Path

from PySide6.QtCore import QObject, Property, QTimer, QUrl, Signal, Slot

from widget_registry import WidgetRegistry, review_manifest


READ_ERROR = 'The saved widget extensions could not be read.'


class WidgetExtensions(QObject):
    changed = Signal()
    draftChanged = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.active = os.environ.get('LUMA_WIDGET_MANAGER') == '1'
        self.registry = None
        self.entries = []
        self.editing = None
        self.importing = False
        self.error = ''
        if self.active:
            self.registry = WidgetRegistry(Path(os.environ['XDG_CONFIG_HOME']))
            self.timer = QTimer(self, interval=900)
            self.timer.timeout.connect(self.refresh)
            self.timer.start()
            self.refresh()

    @Property(bool, constant=True)
    def available(self):
        return self.active

    @Property(QUrl, constant=True)
    def home(self):
        return QUrl.fromLocalFile(str(Path.home()))

    @Property('QVariantList', notify=changed)
    def items(self):
        return [dict(id=row['id'], label=row['label'], enabled=row['enabled']) for row in self.entries]

    @Property(str, notify=changed)
    def message(self):
        return self.error

    @Property('QVariantMap', notify=draftChanged)
    def draft(self):
        if self.editing is None:
            return {}
        details = {key: value for key, value in self.editing.items() if key != 'source'}
        return dict(details, importing=self.importing)

    def report(self, message):
        if self.error != message:
            self.error = message
            self.changed.emit()

    def refresh(self):
        try:
            entries = self.registry.read()
        except (OSError, ValueError, RecursionError):
            self.report(READ_ERROR)
            return
        if self.error == READ_ERROR:
            self.report('')
        if entries != self.entries:
            self.entries = entries
            self.changed.emit()

    def begin(self, entry, *, importing):
        self.report('')
        self.editing = entry
        self.importing = importing
        self.draftChanged.emit()

    @Slot(QUrl)
    def importManifest(self, url):
        if not self.active or not url.isLocalFile():
            return
        try:
            entry = review_manifest(Path(url.toLocalFile()))
        except (OSError, ValueError, RecursionError) as error:
            self.report(f'Could not open the widget manifest. {error}')
            return
        self.begin(entry, importing=True)

    @Slot(str)
    def select(self, identifier):
        if not self.active:
            return
        self.refresh()
        for entry in self.entries:
            if entry['id'] == identifier:
                self.begin(entry, importing=False)
                return

    @Slot()
    def cancel(self):
        self.begin(None, importing=False)

    @Slot(bool, bool, bool)
    def save(self, clock, uptime, enabled):
        if not self.active or self.editing is None:
            return
        permissions = [name for name, granted in [('read_clock', clock), ('read_uptime', uptime)] if granted]
        changes = dict(permissions=permissions, enabled=enabled)
        try:
            if self.importing:
                self.registry.install(dict(self.editing, **changes))
            else:
                self.registry.update(self.editing, changes=changes)
        except (OSError, ValueError, RecursionError) as error:
            self.report(f'Could not save the extension. {error}')
            return
        self.cancel()
        self.refresh()

    @Slot()
    def remove(self):
        if not self.active or self.editing is None or self.importing:
            return
        try:
            self.registry.update(self.editing)
        except (OSError, ValueError, RecursionError) as error:
            self.report(f'Could not remove the extension. {error}')
            return
        self.cancel()
        self.refresh()
