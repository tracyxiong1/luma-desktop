"""Edit one revision of the compositor's system shortcut bindings."""
from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot


ACTIONS = ('show_desktop', 'lock_session', 'stop_sharing', 'workspace_overview', 'application_overview')


class ShortcutSettings(QObject):
    changed = Signal()

    def __init__(self, displays):
        super().__init__(displays)
        self.displays = displays
        self.current = {}
        self.draft = {}
        self.revision = 0
        self.request = None
        self.message = ''
        self.timer = QTimer(self, singleShot=True, interval=5000)
        self.timer.timeout.connect(self.timeout)

    @Property('QVariantMap', notify=changed)
    def model(self):
        current = self.current.get('bindings', {})
        storage = (self.current.get('storage') or {}).get('status', '')
        ready = bool(current)
        dirty = ready and self.draft != current
        stale = ready and self.revision != self.current['revision']
        conflict = ready and len({self.draft[action] for action in ACTIONS}) != len(ACTIONS)
        retry = storage == 'write_failed'
        message = self.message
        if stale:
            message = self.tr('Shortcuts changed. Reload the current bindings before editing.')
        elif conflict:
            message = self.tr('Each shortcut needs a different key.')
        elif self.request is None and not dirty:
            if retry or self.current.get('storage_unavailable'):
                message = self.tr('The shortcuts are active. The profile could not be saved.')
            elif storage == 'saving':
                message = self.tr('Saving shortcuts…')
            elif self.current.get('read_failed'):
                message = self.tr('Saved shortcuts could not be read. The defaults are active.')
        return dict(ready=ready, pending=self.request is not None, draft=self.draft,
                    keys=[dict(key=key, label='Super+'+key.upper()) for key in self.current.get('keys', ())],
                    message=message, stale=stale, conflict=conflict,
                    can_apply=ready and self.request is None and not stale and not conflict
                        and (dirty or retry or self.current.get('read_failed', False)),
                    can_reset=ready and self.request is None and not stale and (
                        self.draft != self.current['defaults'] or self.current.get('read_failed', False)),
                    storage=storage, active=current, revision=self.current.get('revision', 0))

    def update(self, value):
        if not value or value == self.current or value['revision'] < self.current.get('revision', 0):
            return
        if not self.current or self.draft == self.current['bindings']:
            self.draft = dict(value['bindings'])
            self.revision = value['revision']
        self.current = value
        self.changed.emit()

    @Slot(str, str)
    def select(self, action, key):
        if (self.request is None and action in ACTIONS and key in self.current.get('keys', ())
                and self.revision == self.current['revision']):
            self.draft[action] = key
            self.message = ''
            self.changed.emit()

    @Slot()
    def reload(self):
        if self.current and self.request is None:
            self.draft = dict(self.current['bindings'])
            self.revision = self.current['revision']
            self.message = ''
            self.changed.emit()

    @Slot()
    def defaults(self):
        if self.model['can_reset']:
            self.draft = dict(self.current['defaults'])
            self.message = ''
            self.changed.emit()

    @Slot(QObject)
    def apply(self, window):
        if self.model['can_apply'] and self.displays.windowFocused(window):
            self.message = ''
            self.request = self.displays.sequence + 1
            self.timer.start()
            self.displays.send('set_shortcuts', revision=self.revision, bindings=self.draft)
            self.changed.emit()

    def applied(self, reply):
        if reply['id'] != self.request:
            return
        self.request = None
        self.timer.stop()
        if reply.get('status') == 'accepted':
            value = reply['shortcuts']
            if value['revision'] >= self.current.get('revision', 0):
                self.current = value
            self.draft = dict(value['bindings'])
            self.revision = value['revision']
            self.message = self.tr('Shortcuts applied.')
        elif reply.get('reason') == 'keyboard_input_busy':
            self.message = self.tr('Release held keys, then try again.')
        elif reply.get('reason') == 'shortcut_conflict':
            self.message = self.tr('Each shortcut needs a different key.')
        else:
            self.message = self.tr('Could not apply the shortcuts.')
        self.changed.emit()

    def disconnected(self):
        self.timer.stop()
        self.request = None
        self.current = {}
        self.changed.emit()

    def timeout(self):
        if self.request is not None:
            self.displays.requests.pop(self.request, None)
            self.request = None
            self.message = self.tr('Check the current shortcuts before applying again.')
            self.changed.emit()
