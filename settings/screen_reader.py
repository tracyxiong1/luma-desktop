"""Show and change the session's screen reader state from Settings."""

import json
import os
from pathlib import Path

from PySide6.QtCore import QObject, Property, QSaveFile, QTimer, Signal, Slot


class ScreenReaderSettings(QObject):
    changed = Signal()

    def __init__(self, displays):
        super().__init__(displays)
        self.displays = displays
        self.runtime = Path(os.environ['XDG_RUNTIME_DIR'])
        self.available = os.environ.get('LUMA_SCREEN_READER') == '1'
        self.state = ''
        self.pending = False
        self.error = False
        self.timer = QTimer(self, interval=150)
        self.timer.timeout.connect(self.refresh)

    @Property('QVariantMap', notify=changed)
    def model(self):
        return dict(available=self.available, status=self.state, pending=self.pending, error=self.error)

    @Slot(bool)
    def activate(self, visible):
        if visible and self.available:
            self.refresh()
            self.timer.start()
        else:
            self.timer.stop()

    def refresh(self):
        try:
            state = json.loads((self.runtime / 'orca-state.json').read_bytes())['status']
        except (OSError, ValueError, KeyError, TypeError):
            state = ''
        pending = self.pending and (self.runtime / 'orca-request').exists()
        if (self.state, self.pending) != (state, pending):
            self.state, self.pending = state, pending
            self.changed.emit()

    @Slot(QObject)
    def toggle(self, window):
        if (not self.available or self.pending or self.state not in ('off', 'running', 'failed')
                or not self.displays.windowFocused(window)):
            return
        choice = b'off' if self.state == 'running' else b'on'
        request = QSaveFile(str(self.runtime / 'orca-request'))
        saved = request.open(QSaveFile.OpenModeFlag.WriteOnly) and request.write(choice) == len(choice)
        self.pending = saved and request.commit()
        self.error = not self.pending
        self.changed.emit()
