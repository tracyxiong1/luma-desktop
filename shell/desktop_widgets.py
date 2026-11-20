"""Expose fresh desktop widget values from the session supervisor."""
import json
from pathlib import Path
import time

from PySide6.QtCore import QDateTime, QLocale, QObject, Property, QTimer, Signal

from widget_host import STALE_NS


class DesktopWidgets(QObject):
    changed = Signal()

    def __init__(self, snapshot_path, parent):
        super().__init__(parent)
        self._rows = []
        self.snapshot = Path(snapshot_path) if snapshot_path else None
        if self.snapshot:
            self.timer = QTimer(self, interval=500)
            self.timer.timeout.connect(self.refresh)
            self.timer.start()
            self.refresh()

    @Property('QVariantList', notify=changed)
    def rows(self):
        return self._rows

    def refresh(self):
        rows = []
        try:
            with self.snapshot.open('rb') as stream:
                data = stream.read(4097)
            if len(data) <= 4096:
                frame = json.loads(data)
                age = time.monotonic_ns() - frame['received_ns']
                if 0 <= age < STALE_NS:
                    rows = [self.display_row(row) for row in frame['rows']]
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            pass
        if rows != self._rows:
            self._rows = rows
            self.changed.emit()

    @staticmethod
    def display_row(row):
        value = row['value']
        kind = row['type']
        if kind == 'clock':
            value = QLocale().toString(QDateTime.fromSecsSinceEpoch(value).time(), QLocale.LongFormat)
        elif kind == 'uptime':
            hours, seconds = divmod(value, 3600)
            minutes, seconds = divmod(seconds, 60)
            value = f'{hours:d}:{minutes:02d}:{seconds:02d}'
        return {'label': row['label'], 'value': value}
