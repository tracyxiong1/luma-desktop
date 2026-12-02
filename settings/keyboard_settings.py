"""Manage the next keyboard layout for the current session profile."""
import json
import os
from pathlib import Path
import sys

from PySide6.QtCore import QObject, Property, QProcess, QTimer, Signal, Slot


WORKER = Path(__file__).resolve().parents[1] / 'scripts' / 'keyboard_profile.py'


class KeyboardSettings(QObject):
    changed = Signal()

    def __init__(self, window_focused, parent):
        super().__init__(parent)
        self.window_focused = window_focused
        self.path = os.environ.get('LUMA_KEYBOARD_PROFILE', '')
        startup = json.loads(os.environ.get('LUMA_KEYBOARD_STARTUP', '{}'))
        self.current = tuple(startup.get('selection') or ('', ''))
        self.origin = startup.get('origin', 'default')
        self.layouts = {}
        self.saved = ('', '')
        self.draft = self.saved
        self.invalid = False
        self.message = ''
        self.process = None
        self.operation = ''
        self.timer = QTimer(self, singleShot=True, interval=5000)
        self.timer.timeout.connect(self.timeout)

    def label(self, selection):
        layout, variant = selection
        if not layout:
            return self.tr('Session default')
        entry = self.layouts.get(layout, {})
        return next((item['label'] for item in entry.get('variants', []) if item['value'] == variant),
                    f'{layout} ({variant})' if variant else entry.get('label', layout))

    @Property('QVariantMap', notify=changed)
    def model(self):
        layout, variant = self.draft
        ready = bool(self.layouts)
        known = not layout or layout in self.layouts
        layouts = [{'value': '', 'label': self.tr('Session default')}, *self.layouts.values()]
        if not known:
            layouts += [{'value': layout, 'label': layout}]
        variants = [{'value': '', 'label': self.tr('Standard')}]
        if layout and known:
            variants.extend(self.layouts[layout]['variants'])
        if variant and all(item['value'] != variant for item in variants):
            variants.append({'value': variant, 'label': variant})
        return dict(available=bool(self.path), ready=ready, busy=self.process is not None,
                    saving=self.operation == 'save', status=self.message, invalid=self.invalid,
                    active=self.label(self.current), origin=self.origin, next=self.label(self.saved),
                    layouts=layouts, variants=variants, layout=layout, variant=variant,
                    can_save=bool(self.path and ready and known and self.process is None
                                  and (self.invalid or self.draft != self.saved)))

    @Slot()
    def refresh(self):
        if self.process is None and (not self.layouts or self.draft == self.saved):
            self.start('read')

    @Slot(str)
    def selectLayout(self, layout):
        if self.process is None and (not layout or layout in self.layouts) and layout != self.draft[0]:
            self.draft = (layout, '')
            self.message = ''
            self.changed.emit()

    @Slot(str)
    def selectVariant(self, variant):
        layout = self.draft[0]
        variants = self.layouts.get(layout, {}).get('variants', ())
        if self.process is None and (not variant or any(item['value'] == variant for item in variants)):
            self.draft = (layout, variant)
            self.message = ''
            self.changed.emit()

    @Slot(QObject)
    def save(self, window):
        if self.model['can_save'] and self.window_focused(window):
            self.start('save', *self.draft)

    def start(self, operation, *args):
        self.operation = operation
        self.message = ''
        process = self.process = QProcess(self)
        process.finished.connect(lambda code, status: self.finish(process, code == 0 and status == QProcess.NormalExit))
        process.errorOccurred.connect(lambda error: self.start_failed(process, error))
        self.timer.start()
        process.start(sys.executable, ['-B', str(WORKER), operation, self.path, *args])
        self.changed.emit()

    def start_failed(self, process, error):
        if error == QProcess.FailedToStart:
            self.finish(process, False)

    def timeout(self):
        if self.process is not None:
            self.process.kill()

    def finish(self, process, ok):
        if process is not self.process:
            return
        self.process = None
        self.timer.stop()
        operation, self.operation = self.operation, ''
        if ok and operation == 'read':
            try:
                result = json.loads(bytes(process.readAllStandardOutput()))
                self.layouts = {entry['value']: entry for entry in result['layouts']}
                self.saved = self.draft = (result['layout'], result['variant'])
                self.invalid = result['invalid']
            except (ValueError, TypeError, KeyError):
                ok = False
        elif ok:
            self.saved = self.draft
            self.invalid = False
            self.message = self.tr('Saved for the next session.')
        if not ok:
            self.message = (self.tr('Could not save the keyboard layout. Try again.') if operation == 'save'
                            else self.tr('Could not load keyboard layouts. Try again.'))
        process.deleteLater()
        self.changed.emit()

    def close(self):
        if self.process is not None:
            process, self.process = self.process, None
            process.kill()
            process.waitForFinished(1000)
