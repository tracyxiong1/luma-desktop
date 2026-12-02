"""Show the running layout and manage the current profile's startup choice."""
import json
import os
from pathlib import Path
import sys

from PySide6.QtCore import QObject, Property, QProcess, QTimer, Signal, Slot


WORKER = Path(__file__).resolve().parents[1] / 'scripts' / 'keyboard_profile.py'


class KeyboardSettings(QObject):
    changed = Signal()

    def __init__(self, displays):
        super().__init__(displays)
        self.displays = displays
        self.path = os.environ.get('LUMA_KEYBOARD_PROFILE', '')
        startup = json.loads(os.environ.get('LUMA_KEYBOARD_STARTUP', '{}'))
        self.startup = tuple(startup.get('selection') or ('', ''))
        self.origin = startup.get('origin', 'default')
        self.layouts = {}
        self.saved = ('', '')
        self.draft = self.saved
        self.invalid = False
        self.message = ''
        self.process = None
        self.operation = ''
        self.session = {}
        self.live_request = None
        self.timer = QTimer(self, singleShot=True, interval=5000)
        self.timer.timeout.connect(self.timeout)

    def label(self, selection):
        layout, variant = selection
        if not layout:
            return self.tr('Session default')
        entry = self.layouts.get(layout, {})
        return next((item['label'] for item in entry.get('variants', []) if item['value'] == variant),
                    f'{layout} ({variant})' if variant else entry.get('label', layout))

    @property
    def busy(self):
        return (self.process is not None or self.live_request is not None
                or self.session.get('pending') is True)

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
        live = self.session.get('live') is True
        current = (self.session['layout'], self.session['variant']) if self.session else self.startup
        busy = self.busy
        return dict(available=bool(self.path), ready=ready, busy=busy,
                    saving=self.operation == 'save', status=self.message, invalid=self.invalid,
                    active=self.label(current), origin='live' if self.session.get('revision') else self.origin,
                    next=self.label(self.saved), live=live, remote=self.session.get('remote') is True,
                    applying=self.live_request is not None or self.session.get('pending') is True,
                    layouts=layouts, variants=variants, layout=layout, variant=variant,
                    can_save=bool(self.path and ready and known and not busy
                                  and (self.invalid or self.draft != self.saved)),
                    can_apply=live and ready and known and not busy and self.draft != current)

    @Slot()
    def refresh(self):
        if not self.busy and (not self.layouts or self.draft == self.saved):
            self.start('read')

    @Slot(str)
    def selectLayout(self, layout):
        if not self.busy and (not layout or layout in self.layouts) and layout != self.draft[0]:
            self.draft = (layout, '')
            self.message = ''
            self.changed.emit()

    @Slot(str)
    def selectVariant(self, variant):
        layout = self.draft[0]
        variants = self.layouts.get(layout, {}).get('variants', ())
        if not self.busy and (not variant or any(item['value'] == variant for item in variants)):
            self.draft = (layout, variant)
            self.message = ''
            self.changed.emit()

    @Slot(QObject)
    def save(self, window):
        if self.model['can_save'] and self.displays.windowFocused(window):
            self.start('save', *self.draft)

    @Slot(QObject)
    def apply(self, window):
        if self.model['can_apply'] and self.displays.windowFocused(window):
            self.message = ''
            self.live_request = self.displays.sequence + 1
            self.timer.start()
            self.displays.send('set_keyboard_layout', layout=self.draft[0], variant=self.draft[1])
            self.changed.emit()

    def update_session(self, model):
        if model != self.session and model.get('revision', 0) >= self.session.get('revision', 0):
            if self.session.get('pending') and not model.get('pending'):
                if model.get('reverted'):
                    self.message = self.tr('The previous layout was restored.')
                elif model.get('revision') != self.session.get('revision'):
                    self.message = self.tr('Layout applied to this session.')
                else:
                    self.message = self.tr('Could not apply the keyboard layout.')
            self.session = model
            self.changed.emit()

    def applied(self, reply):
        if reply['id'] != self.live_request:
            return
        self.live_request = None
        self.timer.stop()
        if reply.get('status') == 'accepted':
            layout = reply['keyboard_layout']
            self.message = '' if layout.get('pending') else self.tr('Layout applied to this session.')
            self.update_session(layout)
        elif reply.get('reason') == 'keyboard_input_busy':
            self.message = self.tr('Release held keys and finish composing, then try again.')
        else:
            self.message = self.tr('Could not apply the keyboard layout.')
        self.changed.emit()

    def disconnected(self):
        previous = self.session
        self.session = {}
        if self.live_request is not None:
            self.timer.stop()
            self.live_request = None
            self.message = self.tr('Connection lost. Check the current layout before applying again.')
        if previous:
            self.changed.emit()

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
        elif self.live_request is not None:
            self.displays.requests.pop(self.live_request, None)
            self.live_request = None
            self.message = self.tr('Check the current layout before applying again.')
            self.changed.emit()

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
