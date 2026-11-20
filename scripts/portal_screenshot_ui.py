"""Show screenshot consent or select one pixel in an approved snapshot."""
import ctypes
import json
import os
from pathlib import Path
import sys

from qt_runtime import preload_python_gui


def frame_picker(app, engine, request):
    from PySide6.QtCore import QObject, Property, Signal, Slot
    from PySide6.QtGui import QImage
    from PySide6.QtQuick import QQuickImageProvider

    width, height = request['width'], request['height']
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
        decision = None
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
            self.decision = [self._x, self._y] if allowed else None
            app.quit()

    engine.addImageProvider('snapshot', Snapshot())
    picker = Picker()
    context = engine.rootContext()
    context.setContextProperty('picker', picker)
    context.setContextProperty('frameWidth', width)
    context.setContextProperty('frameHeight', height)
    return picker


def main():
    parent = os.getppid()
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != parent:
        return 2
    request = json.loads(sys.stdin.buffer.readline(2048))
    preload_python_gui()

    from PySide6.QtCore import QObject, QUrl, Slot
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    import shiboken6
    from appearance import Appearance

    app = QGuiApplication(sys.argv)
    app.setApplicationName('Luma Screenshot')
    app.setDesktopFileName('org.luma.ScreenshotConsent')

    class Review(QObject):
        allowed = False

        @Slot(bool)
        def finish(self, allowed):
            self.allowed = allowed
            app.quit()

    appearance = Appearance(app)
    engine = QQmlApplicationEngine()
    context = engine.rootContext()
    context.setContextProperty('theme', appearance)
    context.setContextProperty('requestingApplication', request['app_id'])
    if 'frame_fd' in request:
        picker = frame_picker(app, engine, request)
        qml = 'PickColor.qml'
    else:
        picker = None
        review = Review()
        context.setContextProperty('review', review)
        context.setContextProperty('pickColorRequest', request['pick_color'])
        qml = 'ScreenshotConsent.qml'
    engine.load(QUrl.fromLocalFile(str(Path(__file__).resolve().parents[1]/'portal'/qml)))
    if not engine.rootObjects():
        return 2
    try:
        app.exec()
    finally:
        shiboken6.delete(engine)
    if picker is not None:
        reply = json.dumps(picker.decision) if picker.decision is not None else 'canceled'
    else:
        reply = 'approved' if review.allowed else 'canceled'
    print(reply, flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
