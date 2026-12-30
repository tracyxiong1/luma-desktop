"""Show screenshot consent or select pixels in an approved snapshot."""
import ctypes
import json
import os
from pathlib import Path
import sys

from qt_runtime import preload_python_gui


class CaptureDecision:
    """Freeze the first completed decision before asking Qt to stop dispatching."""

    def __init__(self, app):
        self.reply = None
        self.quit = app.quit
        app.lastWindowClosed.connect(self.close)

    def close(self):
        if self.reply is None:
            self.reply = 'canceled'

    def _complete(self, reply):
        if self.reply is not None:
            return
        # A single Wayland dispatch can complete a key and a later pointer
        # gesture before app.exec() returns. Freeze selection coordinates too.
        self.reply = reply
        self.quit()

    def finish(self, value=None):
        self._complete('canceled' if value is None else json.dumps(value))

    def review(self, allowed, source, sources):
        if sources is None:
            self._complete('approved' if allowed else 'canceled')
        else:
            self.finish(source if allowed and 0 <= source < len(sources) else None)


def frame_picker(decision, engine, request):
    from PySide6.QtCore import QObject, Property, Signal, Slot
    from PySide6.QtGui import QImage
    from PySide6.QtQuick import QQuickImageProvider

    width, height = request['width'], request['height']
    outputs = request.get('outputs', [])
    with os.fdopen(request['frame_fd'], 'rb') as frame:
        frame.seek(0)
        rgba = frame.read()
    if len(rgba) != width * height * 4:
        raise ValueError('The approved snapshot is incomplete')
    image = QImage(rgba, width, height, width * 4, QImage.Format.Format_RGBA8888).copy()

    class Snapshot(QQuickImageProvider):
        def __init__(self):
            super().__init__(QQuickImageProvider.ImageType.Image)

        def requestImage(self, image_id, size, requested_size):
            size.setWidth(width)
            size.setHeight(height)
            return image

    class Picker(QObject):
        changed = Signal()
        _x, _y = width//2, height//2

        @Property(int, notify=changed)
        def x(self):
            return self._x

        @Property(int, notify=changed)
        def y(self):
            return self._y

        @Property(str, notify=changed)
        def hexColor(self):
            return image.pixelColor(self._x, self._y).name().upper()

        @Slot(int, int)
        def select(self, x, y):
            position = max(0, min(x, width-1)), max(0, min(y, height-1))
            if position != (self._x, self._y):
                self._x, self._y = position
                self.changed.emit()

        @Slot(bool)
        def finish(self, allowed):
            decision.finish([self._x, self._y] if allowed else None)

    class Region(QObject):
        changed = Signal()

        def __init__(self):
            super().__init__()
            if request.get('window_capture'):
                self.rectangle = [0, 0, width, height]
            else:
                self.rectangle = [width//4, height//4, max(1, width//2), max(1, height//2)]
            self.scope_index = 0
            self.drag = None

        @Property('QVariantList', notify=changed)
        def bounds(self):
            return self.rectangle

        @Property(int, notify=changed)
        def scopeIndex(self):
            return self.scope_index

        def update(self, bounds, scope=0):
            if bounds != self.rectangle or scope != self.scope_index:
                self.rectangle = bounds
                self.scope_index = scope
                self.changed.emit()

        @Slot(int, int)
        def beginDrag(self, x, y):
            self.drag = x, y, self.rectangle, self.scope_index
            self.update([x, y, 1, 1])

        @Slot(int, int)
        def updateDrag(self, x, y):
            if self.drag is not None:
                start_x, start_y, _, _ = self.drag
                self.update([min(x, start_x), min(y, start_y), abs(x-start_x)+1, abs(y-start_y)+1])

        @Slot(int, int)
        def endDrag(self, x, y):
            self.updateDrag(x, y)
            self.drag = None

        @Slot()
        def cancelDrag(self):
            if self.drag is not None:
                self.update(self.drag[2], self.drag[3])
                self.drag = None

        @Slot(int, int, bool)
        def nudge(self, dx, dy, resize):
            if self.drag is not None:
                return
            x, y, w, h = self.rectangle
            if resize:
                w, h = max(1, min(w+dx, width-x)), max(1, min(h+dy, height-y))
            else:
                x, y = max(0, min(x+dx, width-w)), max(0, min(y+dy, height-h))
            self.update([x, y, w, h])

        @Slot()
        def selectAll(self):
            self.update([0, 0, width, height], len(outputs)+1)

        @Slot(int)
        def selectScope(self, index):
            if index == len(outputs)+1:
                self.selectAll()
            elif 0 < index <= len(outputs):
                self.update(outputs[index-1], index)
            elif index == 0:
                self.update(self.rectangle)

        @Slot(bool)
        def finish(self, allowed):
            if allowed and self.drag is not None:
                return
            decision.finish(self.rectangle if allowed else None)

    engine.addImageProvider('snapshot', Snapshot())
    picker = Picker() if request['mode'] == 'color' else Region()
    context = engine.rootContext()
    context.setContextProperty('picker', picker)
    context.setContextProperty('frameWidth', width)
    context.setContextProperty('frameHeight', height)
    context.setContextProperty('captureDisplayCount', len(outputs))
    return picker


def main():
    # Luma draws the title bar and resize frame inside the window.
    os.environ["QT_WAYLAND_DISABLE_WINDOWDECORATION"] = "1"
    parent = os.getppid()
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != parent:
        return 2
    request = json.loads(sys.stdin.buffer.readline(64 * 1024))
    preload_python_gui()

    from PySide6.QtCore import QObject, QUrl, Slot
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    import shiboken6
    from appearance import Appearance
    from dialog_translations import DialogTranslator
    from output_observer import OutputObserver

    app = QGuiApplication(sys.argv)
    casting = request['mode'] == 'screen-share'
    app.setApplicationName('Luma Screen Sharing' if casting else 'Luma Screenshot')
    app.setDesktopFileName('org.luma.ScreencastConsent' if casting else 'org.luma.ScreenshotConsent')
    decision = CaptureDecision(app)

    class Review(QObject):
        @Slot(bool, int)
        def finish(self, allowed, source):
            decision.review(allowed, source, request['sources'] if casting else None)

    class WindowReview(QObject):
        @Slot(int)
        def finish(self, choice):
            decision.finish(choice if 0 <= choice < len(request['windows']) else None)

    appearance = Appearance(app, translator=DialogTranslator)
    engine = QQmlApplicationEngine()
    context = engine.rootContext()
    appearance.bind_engine(engine)
    context.setContextProperty('requestingApplication', request['app_id'])
    context.setContextProperty('forTextRecognition', request.get('purpose') == 'screen-text')
    context.setContextProperty('windowCapture', bool(request.get('window_capture')))
    if 'frame_fd' in request:
        picker = frame_picker(decision, engine, request)
        qml = 'PickColor.qml' if request['mode'] == 'color' else 'SelectRegion.qml'
    elif request['mode'] == 'window-list':
        picker = WindowReview()
        context.setContextProperty('windowReview', picker)
        context.setContextProperty('windowChoices', request['windows'])
        qml = 'ChooseTextWindow.qml'
    else:
        review = Review()
        context.setContextProperty('review', review)
        context.setContextProperty('captureMode', request['mode'])
        context.setContextProperty('sourceChoices', request.get('sources', []))
        qml = 'ScreenshotConsent.qml'
    outputs = OutputObserver(app)
    context.setContextProperty('outputs', outputs)
    engine.load(QUrl.fromLocalFile(str(Path(__file__).resolve().parents[1]/'portal'/qml)))
    if not engine.rootObjects():
        return 2
    outputs.show_fitted_window(engine.rootObjects()[0])
    try:
        app.exec()
    finally:
        shiboken6.delete(engine)
    print(decision.reply or 'canceled', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
